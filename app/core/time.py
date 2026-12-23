"""绝对时刻的统一 UTC 转换。"""

from datetime import datetime, timezone


def as_utc(value: datetime) -> datetime:
    # 数据库会话统一使用 UTC；SQLite 测试读回的时间可能缺少时区标记。
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
