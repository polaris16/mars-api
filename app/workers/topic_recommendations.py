"""为已有用户补齐首次首页推荐名单。"""

import argparse

from sqlalchemy import exists, func, or_, select

from app.db.database import SessionLocal
from app.models import User, UserInterest, UserTopic
from app.services.user_topic_service import refresh_recommendations


def _eligible_users():
    has_used_app = or_(
        User.onboarding_completed.is_(True),
        exists().where(UserInterest.user_id == User.id, UserInterest.is_del.is_(False)),
        exists().where(
            UserTopic.user_id == User.id, UserTopic.is_del.is_(False), UserTopic.selected_at.is_not(None),
        ),
    )
    has_recommendations = exists().where(
        UserTopic.user_id == User.id, UserTopic.is_del.is_(False), UserTopic.recommended_at.is_not(None),
    )
    return select(User.id).where(User.is_del.is_(False), has_used_app, ~has_recommendations)


def initialize_missing_recommendations(session_factory, batch_size):
    """以用户为事务边界补齐名单，保留此前已生成的推荐。"""
    scanned, initialized, topics, last_id = 0, 0, 0, 0
    with session_factory() as db:
        while True:
            with db.begin():
                user_ids = db.scalars(
                    _eligible_users().where(User.id > last_id).order_by(User.id).limit(batch_size)
                ).all()
            if not user_ids:
                return scanned, initialized, topics
            last_id = user_ids[-1]
            for user_id in user_ids:
                scanned += 1
                with db.begin():
                    db.scalar(select(User.id).where(User.id == user_id).with_for_update())
                    # 等待并发兴趣保存提交后再复核，避免覆盖刚产生的名单。
                    if db.scalar(_eligible_users().where(User.id == user_id)) is None:
                        continue
                    count = refresh_recommendations(db, user_id, actor=None)
                    if count:
                        initialized += 1
                        topics += count


def main():
    parser = argparse.ArgumentParser(description="初始化存量用户的话题推荐")
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--dry-run", action="store_true", help="只统计待初始化用户")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size 必须为正整数")
    if args.dry_run:
        with SessionLocal() as db:
            pending = db.scalar(select(func.count()).select_from(_eligible_users().subquery()))
        print(f"待初始化用户 {pending} 人")
        return
    scanned, initialized, topics = initialize_missing_recommendations(SessionLocal, args.batch_size)
    print(f"检查 {scanned} 人，已为 {initialized} 人生成 {topics} 条推荐")


if __name__ == "__main__":
    main()
