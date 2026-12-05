"""Add wish analysis, sharing and photo achievement cards."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261204_02"
down_revision = "20261204_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('t_memory_wish',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('owner_user_id', sa.BigInteger(), nullable=False, comment='心愿所属用户'),
    sa.Column('intent_key', sa.String(length=64), nullable=False, comment='归并意图指纹'),
    sa.Column('title', sa.String(length=100), nullable=False, comment='本人心愿标题'),
    sa.Column('summary', sa.Text(), nullable=False, comment='本人心愿简述'),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False, comment='有效或归档'),
    sa.Column('strength', sa.Integer(), server_default='0', nullable=False, comment='有效表达总分'),
    sa.Column('expression_count', sa.Integer(), server_default='0', nullable=False, comment='有效表达数'),
    sa.Column('last_expressed_at', sa.DateTime(timezone=True), nullable=True, comment='最后表达时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint("status IN ('active','archived') AND strength >= 0 AND expression_count >= 0", name='ck_memory_wish_status'),
    sa.ForeignKeyConstraint(['owner_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('owner_user_id', 'intent_key', name='uq_memory_wish_intent'),
    comment='归并心愿'
    )
    op.create_index('idx_memory_wish_owner_sort', 't_memory_wish', ['owner_user_id', 'status', 'strength', 'last_expressed_at', 'id'], unique=False)
    op.create_table('t_memory_wish_evidence',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('wish_id', sa.BigInteger(), nullable=False, comment='所属心愿'),
    sa.Column('fragment_id', sa.BigInteger(), nullable=False, comment='录音片段'),
    sa.Column('source_revision_id', sa.BigInteger(), nullable=False, comment='原文版本'),
    sa.Column('draft_version_id', sa.BigInteger(), nullable=False, comment='整理稿版本'),
    sa.Column('analysis_job_id', sa.BigInteger(), nullable=False, comment='识别任务'),
    sa.Column('audio_content_sha256', sa.String(length=64), nullable=False, comment='原音频摘要'),
    sa.Column('expressed_at', sa.DateTime(timezone=True), nullable=False, comment='录制时间'),
    sa.Column('title', sa.String(length=100), nullable=False, comment='单段证据支持的标题'),
    sa.Column('summary', sa.Text(), nullable=False, comment='单段证据支持的简述'),
    sa.Column('source_quote', sa.Text(), nullable=False, comment='原文逐字引句'),
    sa.Column('source_start_offset', sa.Integer(), nullable=False, comment='含起点的字符位置'),
    sa.Column('source_end_offset', sa.Integer(), nullable=False, comment='不含终点的字符位置'),
    sa.Column('draft_ranges', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False, comment='整理稿段落与字符定位'),
    sa.Column('expression_weight', sa.SmallInteger(), nullable=False, comment='表达分值一或二'),
    sa.Column('confidence', sa.Numeric(precision=4, scale=3), nullable=False, comment='模型判断可信度'),
    sa.Column('share_eligible', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='证据可独立支撑分享'),
    sa.Column('superseded_at', sa.DateTime(timezone=True), nullable=True, comment='失效时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint("jsonb_typeof(draft_ranges) = 'array'", name='ck_memory_wish_evidence_ranges'),
    sa.CheckConstraint('expression_weight IN (1,2) AND confidence BETWEEN 0 AND 1', name='ck_memory_wish_evidence_score'),
    sa.CheckConstraint('source_start_offset >= 0 AND source_end_offset > source_start_offset AND length(trim(source_quote)) > 0', name='ck_memory_wish_evidence_quote'),
    sa.ForeignKeyConstraint(['analysis_job_id'], ['t_ai_processing_job.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['draft_version_id'], ['t_memory_draft_version.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['fragment_id'], ['t_memory_fragment.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_revision_id'], ['t_memory_source_revision.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['wish_id'], ['t_memory_wish.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    comment='录音心愿可定位证据'
    )
    op.create_index('idx_memory_wish_evidence_audio', 't_memory_wish_evidence', ['wish_id', 'audio_content_sha256'], unique=False)
    op.create_index('idx_memory_wish_evidence_fragment', 't_memory_wish_evidence', ['fragment_id', 'draft_version_id'], unique=False)
    op.create_index('uq_memory_wish_evidence_active', 't_memory_wish_evidence', ['wish_id', 'fragment_id'], unique=True, postgresql_where=sa.text('NOT is_del AND superseded_at IS NULL'))
    op.create_table('t_memory_wish_share_setting',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('owner_user_id', sa.BigInteger(), nullable=False, comment='授权者'),
    sa.Column('recipient_user_id', sa.BigInteger(), nullable=False, comment='接收者'),
    sa.Column('source_relationship_id', sa.BigInteger(), nullable=False, comment='定向好友关系'),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True, comment='关闭时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint('owner_user_id <> recipient_user_id', name='ck_memory_wish_setting_distinct'),
    sa.ForeignKeyConstraint(['owner_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['recipient_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_relationship_id'], ['t_user_relationship.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    comment='好友心愿自动分享设置'
    )
    op.create_index('idx_memory_wish_setting_recipient', 't_memory_wish_share_setting', ['recipient_user_id', 'owner_user_id'], unique=False)
    op.create_index('uq_memory_wish_setting_active', 't_memory_wish_share_setting', ['owner_user_id', 'recipient_user_id'], unique=True, postgresql_where=sa.text('NOT is_del AND revoked_at IS NULL'))
    op.create_table('t_memory_wish_feedback',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('wish_id', sa.BigInteger(), nullable=False, comment='心愿'),
    sa.Column('actor_user_id', sa.BigInteger(), nullable=False, comment='标记人'),
    sa.Column('status', sa.String(length=16), nullable=False, comment='有效或无效'),
    sa.Column('seen_expression_keys', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False, comment='标记时可见的独立表达摘要'),
    sa.Column('request_id', sa.Uuid(), nullable=False, comment='请求幂等键'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint("status IN ('valid','invalid') AND jsonb_typeof(seen_expression_keys) = 'array'", name='ck_memory_wish_feedback_status'),
    sa.ForeignKeyConstraint(['actor_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['wish_id'], ['t_memory_wish.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('wish_id', 'actor_user_id', 'request_id', name='uq_memory_wish_feedback_request'),
    comment='接收者的心愿标记历史'
    )
    op.create_index('idx_memory_wish_feedback_actor', 't_memory_wish_feedback', ['actor_user_id', 'wish_id', 'id'], unique=False)
    op.create_table('t_memory_wish_fulfillment',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('wish_id', sa.BigInteger(), nullable=False, comment='唯一实现的心愿'),
    sa.Column('actor_user_id', sa.BigInteger(), nullable=False, comment='首次记录实现者'),
    sa.Column('visible_evidence_id', sa.BigInteger(), nullable=True, comment='操作时可见的一条证据'),
    sa.Column('note', sa.String(length=500), nullable=True, comment='实现说明'),
    sa.Column('request_id', sa.Uuid(), nullable=False, comment='请求幂等键'),
    sa.Column('fulfilled_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='服务端记录的实现时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.ForeignKeyConstraint(['actor_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['visible_evidence_id'], ['t_memory_wish_evidence.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['wish_id'], ['t_memory_wish.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('wish_id'),
    comment='心愿的线下实现记录'
    )
    op.create_index('idx_memory_wish_fulfillment_actor', 't_memory_wish_fulfillment', ['actor_user_id', 'fulfilled_at', 'id'], unique=False)
    op.create_table('t_memory_wish_achievement',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('recipient_user_id', sa.BigInteger(), nullable=False, comment='获得者'),
    sa.Column('kind', sa.String(length=16), nullable=False, comment='成果卡或里程碑'),
    sa.Column('fulfillment_id', sa.BigInteger(), nullable=True, comment='成果对应的实现'),
    sa.Column('milestone_count', sa.Integer(), nullable=True, comment='祝福累计阈值'),
    sa.Column('title', sa.String(length=100), nullable=False, comment='成果卡或祝福标题'),
    sa.Column('body', sa.String(length=500), nullable=False, comment='通用成果或祝福正文'),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True, comment='生成照片卡或发放祝福的时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint("(kind = 'fulfilled' AND fulfillment_id IS NOT NULL AND milestone_count IS NULL) OR (kind = 'milestone' AND fulfillment_id IS NULL AND milestone_count > 0 AND milestone_count IS NOT NULL AND published_at IS NOT NULL)", name='ck_memory_wish_achievement_kind'),
    sa.ForeignKeyConstraint(['fulfillment_id'], ['t_memory_wish_fulfillment.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['recipient_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('fulfillment_id'),
    sa.UniqueConstraint('recipient_user_id', 'milestone_count', name='uq_memory_wish_achievement_milestone'),
    comment='实现成果卡与个人祝福'
    )
    op.create_index('idx_memory_wish_achievement_recipient', 't_memory_wish_achievement', ['recipient_user_id', 'created_at', 'id'], unique=False)
    op.create_table('t_memory_wish_achievement_share',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('achievement_id', sa.BigInteger(), nullable=False, comment='分享的成果卡'),
    sa.Column('sender_user_id', sa.BigInteger(), nullable=False, comment='发送者'),
    sa.Column('recipient_user_id', sa.BigInteger(), nullable=False, comment='接收者'),
    sa.Column('source_relationship_id', sa.BigInteger(), nullable=False, comment='发送时定向好友关系'),
    sa.Column('parent_share_id', sa.BigInteger(), nullable=True, comment='转发来源'),
    sa.Column('include_photos', sa.Boolean(), server_default=sa.text('true'), nullable=False, comment='是否授权查看照片'),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True, comment='撤回时间'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint('sender_user_id <> recipient_user_id', name='ck_memory_wish_card_share_distinct'),
    sa.ForeignKeyConstraint(['achievement_id'], ['t_memory_wish_achievement.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['parent_share_id'], ['t_memory_wish_achievement_share.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['recipient_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['sender_user_id'], ['t_user.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_relationship_id'], ['t_user_relationship.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    comment='好友成果卡分享授权'
    )
    op.create_index('idx_memory_wish_card_share_parent', 't_memory_wish_achievement_share', ['parent_share_id'], unique=False)
    op.create_index('idx_memory_wish_card_share_recipient', 't_memory_wish_achievement_share', ['recipient_user_id', 'created_at', 'id'], unique=False)
    op.create_table('t_memory_wish_achievement_photo',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False, comment='主键 ID'),
    sa.Column('achievement_id', sa.BigInteger(), nullable=False, comment='照片所属成果卡'),
    sa.Column('asset_id', sa.BigInteger(), nullable=False, comment='本卡独立上传对象'),
    sa.Column('position', sa.SmallInteger(), nullable=False, comment='展示顺序首张作封面'),
    sa.Column('created_by', sa.BigInteger(), nullable=True, comment='创建人 ID'),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='创建时间'),
    sa.Column('updated_by', sa.BigInteger(), nullable=True, comment='更新人 ID'),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False, comment='更新时间'),
    sa.Column('is_del', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否软删除'),
    sa.CheckConstraint('position BETWEEN 1 AND 9', name='ck_memory_wish_card_photo_position'),
    sa.ForeignKeyConstraint(['achievement_id'], ['t_memory_wish_achievement.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['asset_id'], ['t_media_asset.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('achievement_id', 'position', name='uq_memory_wish_card_photo_position'),
    sa.UniqueConstraint('asset_id'),
    comment='成果卡照片与展示顺序'
    )
    op.add_column("t_memory_fragment", sa.Column("wish_external_scope", sa.String(64),
                  comment="本人授权的外部心愿处理配置指纹"))
    op.add_column("t_chat_message", sa.Column("wish_achievement_share_id", sa.BigInteger(),
                  comment="心愿照片成就卡分享授权 ID"))
    op.alter_column(
        "t_chat_message", "message_type", existing_type=sa.String(30),
        comment="内容类型：text 文字、partner_card 青年伙伴卡片、wish_achievement_card 心愿成果卡",
    )
    op.create_unique_constraint("uq_chat_message_wish_share", "t_chat_message", ["wish_achievement_share_id"])
    op.create_foreign_key("fk_chat_message_wish_share", "t_chat_message", "t_memory_wish_achievement_share",
                          ["wish_achievement_share_id"], ["id"], ondelete="RESTRICT")
    op.drop_constraint("ck_chat_message_content", "t_chat_message", type_="check")
    op.create_check_constraint("ck_chat_message_content", "t_chat_message", "(message_type = 'text' AND body_text IS NOT NULL AND char_length(body_text) BETWEEN 1 AND 2000 AND btrim(body_text) <> '' AND partner_id IS NULL AND wish_achievement_share_id IS NULL) OR (message_type = 'partner_card' AND body_text IS NULL AND partner_id IS NOT NULL AND wish_achievement_share_id IS NULL) OR (message_type = 'wish_achievement_card' AND body_text IS NULL AND partner_id IS NULL AND wish_achievement_share_id IS NOT NULL)")
    op.drop_constraint("ck_t_media_asset_purpose", "t_media_asset", type_="check")
    op.create_check_constraint("ck_t_media_asset_purpose", "t_media_asset", "purpose IN ('recording', 'source', 'attachment', 'product_reference', 'experience_source', 'experience_generated', 'partner_photo', 'partner_identity', 'user_avatar', 'family_prompt_media', 'wish_achievement_photo')")
    op.create_check_constraint("ck_media_asset_wish_achievement_photo", "t_media_asset", "purpose <> 'wish_achievement_photo' OR media_type = 'image'")
    op.alter_column(
        "t_media_asset", "purpose", existing_type=sa.String(30),
        comment="用途：录音、片段来源、附件、家人点题、用户头像、产品体验图片、伙伴照片或心愿成就卡照片",
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM t_memory_wish)
                OR EXISTS (SELECT 1 FROM t_media_asset WHERE purpose = 'wish_achievement_photo')
                OR EXISTS (SELECT 1 FROM t_ai_processing_job WHERE job_type = 'extract_memory_wishes')
                OR EXISTS (SELECT 1 FROM t_memory_wish_share_setting)
                OR EXISTS (SELECT 1 FROM t_memory_fragment WHERE wish_external_scope IS NOT NULL)
            THEN
                RAISE EXCEPTION 'Wish history and consent must be migrated before downgrade';
            END IF;
        END $$;
    """)
    op.drop_constraint("ck_t_media_asset_purpose", "t_media_asset", type_="check")
    op.drop_constraint("ck_media_asset_wish_achievement_photo", "t_media_asset", type_="check")
    op.alter_column(
        "t_media_asset", "purpose", existing_type=sa.String(30),
        comment="用途：录音、片段来源、附件、家人点题、用户头像、产品体验图片或伙伴照片",
    )
    op.create_check_constraint("ck_t_media_asset_purpose", "t_media_asset", "purpose IN ('recording', 'source', 'attachment', 'product_reference', 'experience_source', 'experience_generated', 'partner_photo', 'partner_identity', 'user_avatar', 'family_prompt_media')")
    op.drop_constraint("ck_chat_message_content", "t_chat_message", type_="check")
    op.drop_constraint("fk_chat_message_wish_share", "t_chat_message", type_="foreignkey")
    op.drop_constraint("uq_chat_message_wish_share", "t_chat_message", type_="unique")
    op.drop_column("t_chat_message", "wish_achievement_share_id")
    op.alter_column(
        "t_chat_message", "message_type", existing_type=sa.String(30),
        comment="内容类型：text 文字、partner_card 青年伙伴卡片",
    )
    op.create_check_constraint("ck_chat_message_content", "t_chat_message", "(message_type = 'text' AND body_text IS NOT NULL AND char_length(body_text) BETWEEN 1 AND 2000 AND btrim(body_text) <> '' AND partner_id IS NULL) OR (message_type = 'partner_card' AND body_text IS NULL AND partner_id IS NOT NULL)")
    op.drop_column("t_memory_fragment", "wish_external_scope")
    op.drop_table("t_memory_wish_achievement_photo")
    op.drop_table("t_memory_wish_achievement_share")
    op.drop_table("t_memory_wish_achievement")
    op.drop_table("t_memory_wish_fulfillment")
    op.drop_table("t_memory_wish_feedback")
    op.drop_table("t_memory_wish_share_setting")
    op.drop_table("t_memory_wish_evidence")
    op.drop_table("t_memory_wish")
