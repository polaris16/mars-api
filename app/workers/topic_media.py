"""回收过期的话题上传和已移除的说明媒体。"""

import argparse

from app.core.config import get_settings
from app.db.database import SessionLocal
from app.services.object_storage_service import ObjectStorageService
from app.services.topic_media_service import cleanup


def main():
    parser = argparse.ArgumentParser(description="清理已过保留期的话题媒体")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit 必须为正整数")
    settings = get_settings()
    storage = ObjectStorageService(settings.object_storage_mock_public_base_url or "http://localhost:8000")
    with SessionLocal() as db:
        deleted, failed = cleanup(db, storage, args.limit)
    print(f"已清理 {deleted} 项，待重试 {failed} 项")
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
