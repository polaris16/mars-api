"""当前用户的话题关联、推荐记录和不感兴趣标记。"""

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer
from sqlalchemy import PrimaryKeyConstraint, String, text

from app.models.base import AuditFields, Base


class UserTopic(AuditFields, Base):
    __tablename__ = "t_user_topic"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "topic_id", name="pk_t_user_topic"),
        CheckConstraint(
            "(recommended_at IS NULL AND recommendation_rank IS NULL AND recommendation_source IS NULL) "
            "OR (recommended_at IS NOT NULL AND recommendation_rank IS NOT NULL AND recommendation_rank > 0 "
            "AND recommendation_source IS NOT NULL AND recommendation_source IN ('interest', 'general'))",
            name="ck_t_user_topic_recommendation",
        ),
        Index("idx_t_user_topic_topic_id", "topic_id"),
        Index(
            "idx_t_user_topic_recommendation", "user_id", "recommendation_rank", "topic_id",
            postgresql_where=text("NOT is_del AND recommendation_rank IS NOT NULL"),
            sqlite_where=text("NOT is_del AND recommendation_rank IS NOT NULL"),
        ),
        {"comment": "用户的话题关联、稳定推荐及不感兴趣标记"},
    )

    user_id = Column(
        BigInteger, ForeignKey("t_user.id", ondelete="CASCADE", name="fk_t_user_topic_user"),
        nullable=False, comment="话题记录所属用户ID",
    )
    topic_id = Column(
        BigInteger, ForeignKey("t_topic.id", ondelete="CASCADE", name="fk_t_user_topic_topic"),
        nullable=False, comment="关联话题ID",
    )
    recommended_at = Column(DateTime(timezone=True), comment="本次入选稳定推荐的时间")
    recommendation_rank = Column(Integer, comment="稳定推荐排序，从1开始")
    recommendation_source = Column(String(12), comment="推荐原因，interest兴趣或画像，general热门补位")
    selected_at = Column(DateTime(timezone=True), comment="用户首次选择话题建立会话的时间")
    not_interested_at = Column(DateTime(timezone=True), comment="用户标记本话题不感兴趣的时间")
