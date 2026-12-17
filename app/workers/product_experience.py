"""运行换装队列并定期回收超时任务和临时图片。"""

import argparse
import logging
from threading import Event
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.database import SessionLocal
from app.services.object_storage_service import ObjectStorageService
from app.services.product_experience_generation import cleanup_product_experiences, run_next_preview

LOGGER = logging.getLogger(__name__)


def main(argv: list[str] | None = None, stop: Event | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="最多处理一条任务，再执行一次清理")
    args = parser.parse_args(argv)
    stop = stop if stop is not None else Event()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    storage = ObjectStorageService(
        settings.object_storage_mock_public_base_url or "http://localhost:8000"
    )
    next_cleanup = monotonic()
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                processed = run_next_preview(db, storage)
                if not stop.is_set() and monotonic() >= next_cleanup:
                    cleanup_product_experiences(db, storage)
                    next_cleanup = monotonic() + 30
        except SQLAlchemyError:
            LOGGER.error("换装 Worker 数据库操作失败")
            if args.once:
                raise SystemExit(1) from None
            processed = False
        if args.once or stop.wait(0.25 if processed else 2):
            return


if __name__ == "__main__":
    main()
