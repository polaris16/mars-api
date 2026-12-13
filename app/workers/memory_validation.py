"""[新增] 消费回忆录复验队列，支持单次运行和持续轮询。"""

import argparse
import logging
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app.db.database import SessionLocal
from app.services.memory_validation_service import MemoryValidationService


def main(argv: list[str] | None = None, stop: Event | None = None) -> None:
    parser = argparse.ArgumentParser(description="Process queued memory validation jobs")
    parser.add_argument("--once", action="store_true", help="process one available job")
    args = parser.parse_args(argv)
    stop = stop if stop is not None else Event()
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    service = MemoryValidationService()
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                processed = service.run(db)
        except SQLAlchemyError:
            logger.error("Memory validation worker encountered a database error.")
            if args.once:
                raise SystemExit(1) from None
            if stop.wait(5):
                return
            continue
        if args.once:
            return
        if not processed and stop.wait(1):
            return


if __name__ == "__main__":
    main()
