"""运行方式：uv run python -m app.workers.memory_extraction"""

import argparse
import logging
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app.db.database import SessionLocal
from app.services.memory_extraction_service import MemoryExtractionService
from app.services.memory_interview_service import GENERATE, SUMMARIZE
from app.services.memory_interview_worker import MemoryInterviewWorker
from app.services.memory_pipeline import MemoryPipelineService
from app.services.wish_processing import WishWorker


def main(argv: list[str] | None = None, stop: Event | None = None) -> None:
    parser = argparse.ArgumentParser(description="Process queued memory extraction jobs")
    parser.add_argument("--once", action="store_true", help="attempt to process one available job")
    args = parser.parse_args(argv)
    stop = stop if stop is not None else Event()
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    service = MemoryExtractionService()
    pipeline = MemoryPipelineService(service.settings)
    interview = MemoryInterviewWorker(service.settings)
    wishes = WishWorker(service.settings)
    if not (service.model.available or pipeline.asr.available):
        parser.exit(2, "The AI text and ASR providers are unavailable.\n")
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                processed = False
                for execute in (
                    lambda: pipeline.run(db, "asr"),
                    lambda: pipeline.run(db, "organization"),
                    # [新增] 等待整理稿的访谈任务复用同一 Worker。
                    lambda: interview.run(db, SUMMARIZE),
                    lambda: interview.run(db, GENERATE),
                    lambda: service.run(db),
                    lambda: wishes.run(db),
                ):
                    processed = execute() or processed
                    if stop.is_set() or (processed and args.once):
                        break
        except SQLAlchemyError:
            # Avoid logging query parameters or model input.
            logger.error("Memory extraction worker encountered a database error.")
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
