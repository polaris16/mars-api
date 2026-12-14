"""定期清理换装临时图片及已超时的同步任务。"""

import argparse
import logging

from app.core.config import get_settings
from app.db.database import SessionLocal
from app.services.object_storage_service import ObjectStorageService
from app.services.product_experience_generation import cleanup_product_experiences


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit 必须为正数")

    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    storage = ObjectStorageService(
        settings.object_storage_mock_public_base_url or "http://localhost:8000"
    )
    with SessionLocal() as db:
        failed, deleted = cleanup_product_experiences(db, storage, limit=args.limit)
    print(f"已标记 {failed} 个超时任务，已删除 {deleted} 个文件")


if __name__ == "__main__":
    main()
