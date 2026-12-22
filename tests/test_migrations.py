"""在临时 SQLite 数据库验证真实迁移流程，不访问 PostgreSQL。"""

import re
from io import StringIO
from pathlib import Path
from shutil import copyfile

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, inspect

from app.models import Base


def test_product_price_migration_preserves_unpriced_versions():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261211_01:20261212_01", sql=True)
    sql = output.getvalue()
    column = Base.metadata.tables["t_product_version"].c.price_minor
    assert "ADD COLUMN price_minor BIGINT;" in sql
    assert f"COMMENT ON COLUMN t_product_version.price_minor IS '{column.comment}'" in sql
    assert "CHECK (price_minor >= 0)" in sql
    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261212_01:20261211_01", sql=True)
    sql = output.getvalue()
    assert sql.index("DROP CONSTRAINT ck_product_version_price_minor") < sql.index("DROP COLUMN price_minor")


def test_automatic_product_round_migration_keeps_legacy_rounds_and_releases_on_downgrade():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261210_03:20261211_01", sql=True)
    sql = output.getvalue()
    assert "billing_mode VARCHAR(12) DEFAULT 'confirm' NOT NULL" in sql
    assert "(balance_id, billing_mode) WHERE status = 'open'" in sql
    assert "(owner_user_id) WHERE status = 'open' AND billing_mode = 'automatic'" in sql
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261211_01:20261210_03", sql=True)
    sql = output.getvalue()
    assert "reserved_count = balance.reserved_count - 1" in sql
    assert "preview.status IN ('queued', 'processing')" in sql
    assert sql.index("SET status = 'expired'") < sql.index("DROP COLUMN billing_mode")


def test_display_icon_revision_expands_the_original_icon_columns():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261207_01:20261207_02", sql=True)
    sql = output.getvalue()
    for name in ("t_topic", "t_benefit_package_item"):
        column = Base.metadata.tables[name].c.icon_key
        assert f"ALTER TABLE {name} ALTER COLUMN icon_key TYPE VARCHAR({column.type.length})" in sql
        assert f"COMMENT ON COLUMN {name}.icon_key IS '{column.comment}'" in sql


def test_recording_title_migration_keeps_existing_rows_unnamed():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261210_02:20261210_03", sql=True)
    sql = output.getvalue()
    column = Base.metadata.tables["t_memory_fragment"].c.title
    assert "ALTER TABLE t_memory_fragment ADD COLUMN title VARCHAR(100);" in sql
    assert f"COMMENT ON COLUMN t_memory_fragment.title IS '{column.comment}'" in sql
    assert "CHECK (title IS NULL OR (source_type = 'audio' AND length(btrim(title)) > 0))" in sql
    assert "UPDATE t_memory_fragment" not in sql
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261210_03:20261210_02", sql=True)
    sql = output.getvalue()
    assert sql.index("DROP CONSTRAINT ck_t_memory_fragment_audio_title") < sql.index("DROP COLUMN title")


def test_user_topic_migration_backfills_associations_and_preserves_source_tables():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261210_01:20261210_02", sql=True)
    sql = output.getvalue()
    table = Base.metadata.tables["t_user_topic"]
    assert "CREATE TABLE t_user_topic" in sql
    for column in table.columns:
        assert column.comment and f"COMMENT ON COLUMN t_user_topic.{column.name} IS '{column.comment}'" in sql
    for constraint in table.constraints:
        assert constraint.name in sql
    assert "MIN(c.selected_at)" in sql
    assert "ON CONFLICT (user_id, topic_id) DO NOTHING" in sql
    assert "FROM t_family_prompt" in sql and "FROM t_memory_interview_question" in sql
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261210_02:20261210_01", sql=True)
    assert re.findall(r"DROP TABLE ([\w_]+)", output.getvalue()) == ["t_user_topic"]


def test_media_origin_url_revision_adds_stable_location_without_backfill():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261204_02:20261205_01", sql=True)
    sql = output.getvalue()
    assert "ALTER TABLE t_media_asset ADD COLUMN origin_url VARCHAR(2048)" in sql
    comment = Base.metadata.tables["t_media_asset"].c.origin_url.comment
    assert f"COMMENT ON COLUMN t_media_asset.origin_url IS '{comment}'" in sql
    assert "UPDATE t_media_asset" not in sql
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261205_01:20261204_02", sql=True)
    assert "ALTER TABLE t_media_asset DROP COLUMN origin_url" in output.getvalue()


def test_wish_revision_creates_all_tables_and_preserves_existing_history():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261204_01:20261204_02", sql=True)
    sql = output.getvalue()
    tables = [table for name, table in Base.metadata.tables.items() if name.startswith("t_memory_wish")]
    assert len(tables) == 8
    for table in tables:
        assert f"CREATE TABLE {table.name}" in sql
        for column in table.columns:
            assert column.comment and f"COMMENT ON COLUMN {table.name}.{column.name}" in sql
    for table, name in (("t_chat_message", "wish_achievement_share_id"), ("t_memory_fragment", "wish_external_scope")):
        assert f"COMMENT ON COLUMN {table}.{name} IS '{Base.metadata.tables[table].c[name].comment}'" in sql
    output.truncate(0)
    output.seek(0)
    command.downgrade(config, "20261204_02:20261204_01", sql=True)
    assert output.getvalue().index("Wish history and consent") < output.getvalue().index("DROP TABLE")


def test_recording_privacy_revision_keeps_completed_empty_shares_and_guards_downgrade():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261203_01:20261204_01", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN is_private BOOLEAN DEFAULT false NOT NULL" in sql
    assert "COMMENT ON COLUMN t_memory_fragment.is_private" in sql
    assert "CONSTRAINT ck_memory_fragment_audio_privacy" in sql
    assert "DROP CONSTRAINT ck_family_prompt_shared_fragments" in sql
    output.truncate(0)
    output.seek(0)
    command.downgrade(config, "20261204_01:20261203_01", sql=True)
    sql = output.getvalue()
    assert sql.index("WHERE is_private") < sql.index("DROP COLUMN is_private")
    assert "ADD CONSTRAINT ck_family_prompt_shared_fragments" in sql


def test_memory_interview_revision_generates_postgresql_sql():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    output = StringIO()
    config.output_buffer = output
    command.upgrade(config, "20261201_02:20261203_01", sql=True)
    sql = output.getvalue()
    for name in ("t_memory_interview_question", "t_memory_interview_reference"):
        assert f"CREATE TABLE {name}" in sql
        for column in Base.metadata.tables[name].columns:
            # 统一话题外键由 20261207_01 添加，旧迁移只校验当时存在的字段。
            if name == "t_memory_interview_question" and column.name == "topic_id":
                continue
            assert column.comment and f"COMMENT ON COLUMN {name}.{column.name}" in sql
    assert "CREATE UNIQUE INDEX uq_interview_question_open" in sql
    output.truncate(0)
    output.seek(0)
    command.downgrade(config, "20261203_01:20261201_02", sql=True)
    sql = output.getvalue()
    assert sql.index("DROP TABLE t_memory_interview_reference") < sql.index(
        "DROP TABLE t_memory_interview_question"
    ) < sql.index("DELETE FROM t_ai_processing_job")


def test_autogenerate_upgrade_downgrade_and_offline_sql(tmp_path, monkeypatch):
    project_root = Path(__file__).resolve().parents[1]
    script_directory = tmp_path / "migrations"
    (script_directory / "versions").mkdir(parents=True)
    for filename in ("env.py", "script.py.mako"):
        copyfile(project_root / "migrations" / filename, script_directory / filename)

    metadata = MetaData()
    Table("migration_probe", metadata, Column("id", Integer, primary_key=True))
    monkeypatch.setattr(Base, "metadata", metadata)

    output = StringIO()
    config = Config(str(project_root / "alembic.ini"), output_buffer=output)
    config.set_main_option("script_location", str(script_directory))

    engine = create_engine(f"sqlite:///{tmp_path / 'migrations.db'}")
    try:
        unmanaged_metadata = MetaData()
        Table("unmanaged", unmanaged_metadata, Column("id", Integer, primary_key=True))
        unmanaged_metadata.create_all(engine)
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            revision = command.revision(config, message="migration probe", autogenerate=True)
            assert revision is not None
            migration_script = Path(revision.path).read_text(encoding="utf-8")
            assert "op.create_table(" in migration_script
            assert "op.drop_table('unmanaged')" not in migration_script

            command.upgrade(config, "head")
            assert inspect(connection).has_table("migration_probe")

            command.downgrade(config, "base")
            assert not inspect(connection).has_table("migration_probe")
            assert inspect(connection).has_table("unmanaged")

        config.attributes.pop("connection")
        command.upgrade(config, "head", sql=True)
        assert "CREATE TABLE migration_probe" in output.getvalue()
        assert "SERIAL" in output.getvalue()
    finally:
        engine.dispose()


def test_reliability_and_schema_comments_generate_offline_postgresql_sql():
    project_root = Path(__file__).resolve().parents[1]
    output = StringIO()
    config = Config(str(project_root / "alembic.ini"), output_buffer=output)
    comments = ScriptDirectory.from_config(config).get_revision("20261119_12").module
    # [删除-旧] updated_by_pipeline = {("t_life_entity", "entity_type"), ("t_memory_element_entity", "relation_type")}
    # [新增] 后续修订的中文注释由对应迁移测试与当前 ORM 对齐。
    updated_later = {
        ("t_life_entity", "entity_type"),
        ("t_memory_element_entity", "relation_type"),
        ("t_user_relationship", "relationship_pair_id"),
        ("t_user_relationship", "relationship_type"),
        ("t_user_relationship", "relation_code"),
    }
    for table_name, (_, current) in comments.TABLE_COMMENTS.items():
        # [删除-旧] assert Base.metadata.tables[table_name].comment == current
        if table_name != "t_user_relationship":
            assert Base.metadata.tables[table_name].comment == current
    for table_name, columns in comments.COLUMN_COMMENTS.items():
        for field, _, current in columns:
            # [删除-旧] if (table_name, field) not in updated_by_pipeline:
            if (table_name, field) not in updated_later:
                assert Base.metadata.tables[table_name].c[field].comment == current

    command.upgrade(config, "20261119_10:20261119_12", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN client_request_key UUID" in sql
    assert "UNIQUE (session_id, created_by, client_request_key)" in sql
    assert "invitation_expires_at = LEAST" in sql
    assert "last_material_at IS DISTINCT FROM latest.recorded_at" in sql
    assert "COMMENT ON TABLE t_auth_session IS '用户登录认证会话'" in sql
    assert "COMMENT ON COLUMN t_memory_element.summary" in sql

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261119_12:20261119_10", sql=True)
    sql = output.getvalue()
    assert "COMMENT ON TABLE t_auth_session IS NULL" in sql
    assert "DROP COLUMN invitation_expires_at" in sql


def test_versioned_memory_migration_creates_current_tables_and_constraints():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261119_12:20261120_01", sql=True)
    sql = output.getvalue()
    tables = (
        "t_memory_source_revision", "t_memory_draft_version", "t_memory_entity_candidate",
        "t_memory_entity_resolution", "t_memory_entity_evidence",
    )
    for name in tables:
        assert f"CREATE TABLE {name}" in sql
        assert f"COMMENT ON TABLE {name}" in sql
    assert "FOREIGN KEY(draft_version_id) REFERENCES t_memory_draft_version (id)" in sql
    for table, column in (("t_life_entity", "entity_type"), ("t_memory_element_entity", "relation_type")):
        assert f"COMMENT ON COLUMN {table}.{column} IS '{Base.metadata.tables[table].c[column].comment}'" in sql
    assert "time_period" in sql

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261120_01:20261119_12", sql=True)
    sql = output.getvalue()
    assert "DROP CONSTRAINT fk_memory_element_draft" in sql
    for name in tables:
        assert f"DROP TABLE {name}" in sql


def test_memory_conflict_review_migration_orders_foreign_keys_and_keeps_history():
    """[新增] 检查冲突表迁移及循环外键的升级、回退顺序。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261120_01:20261120_02", sql=True)
    upgrade_sql = output.getvalue()
    new_tables = (
        "t_memory_conflict_group", "t_memory_conflict_evidence", "t_memory_review_question",
        "t_memory_review_answer", "t_memory_validation_job",
    )
    for table in new_tables:
        assert f"CREATE TABLE {table} (" in upgrade_sql
        assert f"COMMENT ON TABLE {table} IS" in upgrade_sql
    assert upgrade_sql.index("CREATE TABLE t_memory_review_answer (") < upgrade_sql.index(
        "ADD CONSTRAINT fk_memory_group_resolution_answer"
    )
    assert upgrade_sql.index("CREATE TABLE t_memory_validation_job (") < upgrade_sql.index(
        "ADD CONSTRAINT fk_memory_element_validation_job"
    )
    assert "ADD CONSTRAINT ck_memory_conflict_group_job" in upgrade_sql
    assert "UNIQUE (question_id)" in upgrade_sql
    assert "CONSTRAINT ck_memory_review_answer_action_payload CHECK" in upgrade_sql
    assert "CONSTRAINT ck_memory_conflict_evidence_source CHECK" in upgrade_sql
    assert "CONSTRAINT ck_memory_validation_job_lease CHECK" in upgrade_sql
    assert "CREATE UNIQUE INDEX uq_memory_review_question_pending" in upgrade_sql
    assert "CREATE UNIQUE INDEX uq_memory_validation_job_processing" in upgrade_sql
    assert "UPDATE t_memory_" not in upgrade_sql
    assert "DELETE FROM t_memory_" not in upgrade_sql
    assert "DROP " not in upgrade_sql

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261120_02:20261120_01", sql=True)
    downgrade_sql = output.getvalue()
    assert downgrade_sql.index("DROP CONSTRAINT fk_memory_group_resolution_answer") < (
        downgrade_sql.index("DROP TABLE t_memory_review_answer;")
    )
    assert downgrade_sql.index("DROP CONSTRAINT fk_memory_element_validation_job") < (
        downgrade_sql.index("DROP TABLE t_memory_validation_job;")
    )
    assert downgrade_sql.index("DROP TABLE t_memory_conflict_evidence;") < (
        downgrade_sql.index("DROP TABLE t_memory_review_answer;")
    )
    assert "DROP TABLE t_memory_element;" not in downgrade_sql
    assert "DROP TABLE t_memory_conflict;" not in downgrade_sql


def test_graph_event_migration_creates_only_nodes_and_versioned_members():
    """[新增] 核对第五阶段的离线升级、归组约束和回退依赖顺序。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261120_02:20261121_01", sql=True)
    upgrade_sql = output.getvalue()
    event = "t_memory_graph_event"
    member = "t_memory_graph_event_element"
    assert upgrade_sql.count("CREATE TABLE ") == 2
    assert upgrade_sql.index(f"CREATE TABLE {event} (") < upgrade_sql.index(f"CREATE TABLE {member} (")
    assert "CONSTRAINT uq_memory_graph_event_owner_anchor UNIQUE (owner_user_id, anchor_key)" in upgrade_sql
    assert (
        f"CREATE UNIQUE INDEX uq_memory_graph_member_active_element ON {member} (element_id) "
        "WHERE is_del = false AND status = 'active'"
    ) in upgrade_sql
    assert "CONSTRAINT ck_memory_graph_member_identity_basis CHECK" in upgrade_sql
    assert "membership_basis = 'source' AND identity_group_id IS NULL" in upgrade_sql
    assert "membership_basis = 'confirmed_same_event' AND identity_group_id IS NOT NULL" in upgrade_sql
    assert "FOREIGN KEY(draft_version_id) REFERENCES t_memory_draft_version (id) ON DELETE RESTRICT" in upgrade_sql
    for table in (event, member):
        assert f"COMMENT ON TABLE {table} IS" in upgrade_sql
        for column in Base.metadata.tables[table].c:
            assert f"COMMENT ON COLUMN {table}.{column.name} IS '{column.comment}'" in upgrade_sql
    assert "ALTER TABLE" not in upgrade_sql
    assert "INSERT INTO" not in upgrade_sql
    assert "DELETE FROM" not in upgrade_sql
    assert [line for line in upgrade_sql.splitlines() if line.startswith("UPDATE ")] == [
        "UPDATE alembic_version SET version_num='20261121_01' WHERE alembic_version.version_num = '20261120_02';"
    ]

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261121_01:20261120_02", sql=True)
    assert [line for line in output.getvalue().splitlines() if line.startswith("DROP TABLE ")] == [
        f"DROP TABLE {member};",
        f"DROP TABLE {event};",
    ]


def test_contact_migration_extends_relationship_constraints_without_rewriting_rows():
    """[新增] 联系人使用独立的类型与关系码，并保留历史数据。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261121_01:20261121_02", sql=True)
    sql = output.getvalue()
    table = Base.metadata.tables["t_user_relationship"]
    for constraint in table.constraints:
        if constraint.name in {
            "ck_t_user_relationship_type", "ck_t_user_relationship_relation_code",
        }:
            assert f"ADD CONSTRAINT {constraint.name} CHECK ({constraint.sqltext})" in sql
    for name in ("relationship_pair_id", "relationship_type", "relation_code"):
        assert f"COMMENT ON COLUMN {table.name}.{name} IS '{table.c[name].comment}'" in sql
    assert f"COMMENT ON TABLE {table.name} IS '{table.comment}'" in sql
    assert "UPDATE t_user_relationship" not in sql
    assert "DELETE FROM t_user_relationship" not in sql
    assert "CREATE TABLE " not in sql

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261121_02:20261121_01", sql=True)
    sql = output.getvalue()
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP CONSTRAINT")
    assert "DELETE FROM" not in sql


def test_friend_request_message_migration_adds_only_nullable_message():
    """[新增] 原有申请不需要回填，也可继续被 ORM 读取。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261121_02:20261121_03", sql=True)
    table = Base.metadata.tables["t_user_relationship"]
    column = table.c.request_message
    assert column.nullable and column.type.length == 200 and column.server_default is None
    assert [line for line in output.getvalue().splitlines() if line.startswith("ALTER TABLE ")] == [
        "ALTER TABLE t_user_relationship ADD COLUMN request_message VARCHAR(200);"
    ]
    assert f"COMMENT ON COLUMN {table.name}.{column.name} IS '{column.comment}'" in output.getvalue()
    assert "UPDATE t_user_relationship" not in output.getvalue()

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261121_03:20261121_02", sql=True)
    assert "ALTER TABLE t_user_relationship DROP COLUMN request_message;" in output.getvalue()


def test_attachment_copy_migration_keeps_existing_links_and_restores_unique_index_first():
    """[新增] 检查 PostgreSQL 升级、回退及索引的生效范围。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261121_03:20261122_01", sql=True)
    upgrade_sql = output.getvalue()
    column = Base.metadata.tables["t_fragment_attachment"].c.client_file_id
    assert column.nullable and column.server_default is None
    assert "ALTER TABLE t_fragment_attachment ADD COLUMN client_file_id UUID;" in upgrade_sql
    assert (
        f"COMMENT ON COLUMN t_fragment_attachment.client_file_id IS '{column.comment}';"
        in upgrade_sql
    )
    assert "CHECK (client_file_id IS NULL OR created_by IS NOT NULL)" in upgrade_sql
    assert (
        "CREATE INDEX idx_t_fragment_attachment_active_asset ON t_fragment_attachment "
        "(fragment_id, media_asset_id) WHERE is_del = false;" in upgrade_sql
    )
    assert (
        "CREATE UNIQUE INDEX uq_t_fragment_attachment_client_file ON t_fragment_attachment "
        "(fragment_id, created_by, client_file_id) WHERE client_file_id IS NOT NULL;" in upgrade_sql
    )
    assert upgrade_sql.index("CREATE INDEX idx_t_fragment_attachment_active_asset") < (
        upgrade_sql.index("DROP INDEX uq_t_fragment_attachment_active_asset")
    )
    assert "UPDATE t_fragment_attachment" not in upgrade_sql
    assert "DELETE FROM t_fragment_attachment" not in upgrade_sql

    output.seek(0)
    output.truncate()
    command.downgrade(config, "20261122_01:20261121_03", sql=True)
    downgrade_sql = output.getvalue()
    assert downgrade_sql.index(
        "CREATE UNIQUE INDEX uq_t_fragment_attachment_active_asset ON t_fragment_attachment "
        "(fragment_id, media_asset_id) WHERE is_del = false;"
    ) < downgrade_sql.index("DROP INDEX idx_t_fragment_attachment_active_asset")
    assert "ALTER TABLE t_fragment_attachment DROP COLUMN client_file_id;" in downgrade_sql
    assert "DELETE FROM t_fragment_attachment" not in downgrade_sql


def test_media_purpose_comment_matches_model_at_migration_head():
    """[新增] 家人点题起的迁移应将媒体用途注释更新至当前 Model。"""
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261130_01:head", sql=True)
    comments = re.findall(
        r"^COMMENT ON COLUMN t_media_asset\.purpose IS '((?:[^']|'')*)';$",
        output.getvalue(),
        re.M,
    )
    assert comments, "迁移应更新媒体用途的字段注释"
    assert comments[-1].replace("''", "'") == Base.metadata.tables["t_media_asset"].c.purpose.comment


def test_service_location_master_migration_preserves_legacy_association_ids():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261213_01:20261220_01", sql=True)
    upgrade_sql = output.getvalue()
    table = Base.metadata.tables["t_service_location"]

    assert "CREATE TABLE t_service_location" in upgrade_sql
    assert "id BIGSERIAL NOT NULL" in upgrade_sql
    assert "PRIMARY KEY (id)" in upgrade_sql
    assert "service_type VARCHAR(30) NOT NULL" in upgrade_sql
    assert "'benefit'" in upgrade_sql
    assert "'enterprise'" in upgrade_sql
    assert "weekly_opening_hours JSONB DEFAULT '{}'::jsonb NOT NULL" in upgrade_sql
    assert "holiday_opening_overrides JSONB DEFAULT '{}'::jsonb NOT NULL" in upgrade_sql
    assert "temporary_closures JSONB DEFAULT '{}'::jsonb NOT NULL" in upgrade_sql
    assert "old_location.id, 'enterprise', purchase.enterprise_id, 'benefit'" in upgrade_sql
    assert "SET location_id = id WHERE location_id IS NULL" in upgrade_sql
    assert "fk_benefit_grant_location_master" in upgrade_sql
    assert "ALTER TABLE t_benefit_grant_service_location ALTER COLUMN location_id SET NOT NULL" in upgrade_sql
    assert "COMMENT ON TABLE t_service_location IS" in upgrade_sql
    for column in table.columns:
        if column.name in {
            "owner_enabled", "platform_enabled", "supervision_reason",
            "supervision_updated_at", "supervision_updated_by",
        }:
            continue
        assert column.comment and f"COMMENT ON COLUMN t_service_location.{column.name} IS" in upgrade_sql

    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261220_01:20261213_01", sql=True)
    downgrade_sql = output.getvalue()
    assert downgrade_sql.index("DROP CONSTRAINT fk_benefit_grant_location_master") < downgrade_sql.index(
        "DROP COLUMN location_id"
    )
    assert "DROP TABLE t_service_location" in downgrade_sql


def test_service_location_change_migration_adds_owner_switch_and_notification_inbox():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261220_01:20261220_02", sql=True)
    upgrade_sql = output.getvalue()
    assert "ALTER TABLE t_service_location ADD COLUMN owner_enabled BOOLEAN DEFAULT true NOT NULL" in upgrade_sql
    assert "CREATE TABLE t_user_notification" in upgrade_sql
    assert "COMMENT ON COLUMN t_service_location.owner_enabled IS" in upgrade_sql
    assert "uq_user_notification_event" in upgrade_sql
    assert "idx_user_notification_inbox" in upgrade_sql

    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261220_02:20261220_01", sql=True)
    downgrade_sql = output.getvalue()
    assert "DROP TABLE t_user_notification" in downgrade_sql
    assert "ALTER TABLE t_service_location DROP COLUMN owner_enabled" in downgrade_sql


def test_location_supervision_migration_matches_model():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261222_01:20261222_02", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN platform_enabled BOOLEAN DEFAULT true NOT NULL" in sql
    assert "ck_service_location_platform_open" in sql
    for name in ("platform_enabled", "supervision_reason", "supervision_updated_at", "supervision_updated_by"):
        column = Base.metadata.tables["t_service_location"].c[name]
        assert column.comment and f"COMMENT ON COLUMN t_service_location.{name} IS" in sql
    assert "REFERENCES t_user (id) ON DELETE RESTRICT" in sql


def test_notification_audit_comments_migration():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261220_02:20261221_01", sql=True)
    for name in ("created_by", "created_at", "updated_by", "updated_at", "is_del"):
        assert f"COMMENT ON COLUMN t_user_notification.{name} IS" in output.getvalue()
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261221_01:20261220_02", sql=True)
    assert "COMMENT ON COLUMN t_user_notification.created_by IS NULL" in output.getvalue()


def test_partner_availability_location_migration_preserves_legacy_windows():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "20261221_01:20261221_02", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN locations_explicit BOOLEAN DEFAULT false NOT NULL" in sql
    assert "CREATE TABLE t_youth_partner_availability_location" in sql
    assert "PRIMARY KEY (availability_id, service_location_id)" in sql
    assert "REFERENCES t_service_location (id) ON DELETE RESTRICT" in sql
    assert "REFERENCES t_youth_partner_availability (id) ON DELETE RESTRICT" in sql
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, "20261221_02:20261221_01", sql=True)
    sql = output.getvalue()
    assert sql.index("Explicit youth partner location selections must be preserved") < sql.index("DROP TABLE")
