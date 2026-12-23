"""HTTP 绝对时刻统一输出 ISO 8601 UTC，保留原有 Python 类型与输入约束。"""

from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, PlainSerializer, TypeAdapter

from app.core.time import as_utc


UtcDateTime = Annotated[datetime, PlainSerializer(as_utc, return_type=datetime, when_used="json")]
UtcAwareDateTime = Annotated[
    AwareDatetime, PlainSerializer(as_utc, return_type=datetime, when_used="json")
]

_utc_adapter = TypeAdapter(UtcDateTime)


def utc_json_fields(data: dict, *fields: str) -> dict:
    """转换已知业务 JSON 字段的绝对时刻，保留原快照和其他文本。"""
    result = dict(data)
    for field in fields:
        if result.get(field) is not None:
            result[field] = _utc_adapter.dump_python(
                _utc_adapter.validate_python(result[field]), mode="json"
            )
    return result
