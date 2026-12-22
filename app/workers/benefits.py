"""[新增] 清理过期权益码和仍未确认的预约申请。"""

import argparse
import logging
from threading import Event
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.database import SessionLocal
from app.models import (
    BenefitBalance,
    BenefitGrant,
    BenefitIssueRequest,
    BenefitPurchaseBatch,
    BenefitServiceOrder,
)
from app.services.benefit_common import BenefitContext, BenefitKeys, now_utc, utc
from app.services.benefit_catalog import lock_purchase
from app.services.benefit_orders import BenefitOrderService
from app.services.youth_partner_bookings import expire_bookings
from app.services.service_location_lifecycle import reconcile_due_service_locations
from app.services.notification_push import dispatch_notifications


def expire_benefit_records(db, limit: int = 100) -> tuple[int, int]:
    """每次处理有限记录。领取、发放和预约仍按各自的锁顺序串行。"""
    now = now_utc()
    with db.begin():
        grants = db.execute(
            select(BenefitGrant.id, BenefitIssueRequest.purchase_batch_id)
            .join(BenefitIssueRequest, BenefitIssueRequest.id == BenefitGrant.issue_request_id)
            .join(BenefitPurchaseBatch, BenefitPurchaseBatch.id == BenefitIssueRequest.purchase_batch_id)
            .where(BenefitGrant.status == "issued", BenefitGrant.claim_expires_at <= now,
                   BenefitGrant.is_del.is_(False), BenefitPurchaseBatch.is_del.is_(False))
            .order_by(BenefitGrant.claim_expires_at, BenefitGrant.id)
            .limit(limit)
        ).all()
        orders = db.execute(
            select(BenefitServiceOrder.id, BenefitServiceOrder.balance_id)
            .join(BenefitBalance, BenefitBalance.id == BenefitServiceOrder.balance_id)
            .join(BenefitGrant, BenefitGrant.id == BenefitBalance.grant_id)
            .where(
                BenefitServiceOrder.status == "requested",
                BenefitServiceOrder.is_del.is_(False),
                BenefitGrant.valid_until <= now,
            )
            .order_by(BenefitServiceOrder.id)
            .limit(limit)
        ).all()
    expired_grants = expired_orders = 0
    for grant_id, batch_id in grants:
        with db.begin():
            lock_purchase(db, batch_id)
            row = db.get(BenefitGrant, grant_id, with_for_update=True, populate_existing=True)
            if row is not None and not row.is_del and row.status == "issued" and utc(row.claim_expires_at) <= now:
                row.status = "expired"
                row.delivery_ciphertext = None
                row.updated_by, row.updated_at = None, now
                expired_grants += 1
    if orders:
        keys = BenefitKeys()
        service = BenefitOrderService()
        ctx = BenefitContext(db, None)
        for order_id, balance_id in orders:
            with db.begin():
                balance = db.get(BenefitBalance, balance_id, with_for_update=True)
                row = db.get(BenefitServiceOrder, order_id, with_for_update=True)
                if balance is None or row is None or row.status != "requested" or row.is_del:
                    continue
                grant = db.get(BenefitGrant, balance.grant_id)
                if grant is None or grant.valid_until is None or utc(grant.valid_until) > now:
                    continue
                row.status, row.finished_at, row.terminal_reason = (
                    "cancelled",
                    now,
                    "benefit_expired",
                )
                row.updated_by, row.updated_at = None, now
                row.version += 1
                idem = uuid5(NAMESPACE_URL, f"mars:benefit-expiry:{row.id}")
                data = {"reason": "benefit_expired"}
                service.record_event(
                    ctx,
                    row,
                    idem,
                    keys.current,
                    keys.fingerprint(keys.current, "expiry", data),
                    "cancel",
                    "requested",
                    data=data,
                )
                expired_orders += 1
    return expired_grants, expired_orders


def run_once(limit: int = 100) -> tuple[int, int, int, int]:
    with SessionLocal() as db:
        grants, orders = expire_benefit_records(db, limit)
        bookings = expire_bookings(db, limit)
        locations = reconcile_due_service_locations(db, limit)
        dispatch_notifications(db, min(limit, 5))
    return grants, orders, bookings, locations


def main(argv: list[str] | None = None, stop: Event | None = None) -> None:
    parser = argparse.ArgumentParser(description="Reconcile benefit expiry and service locations")
    parser.add_argument("--limit", type=int, default=100, choices=range(1, 1001), metavar="1-1000")
    parser.add_argument("--interval-seconds", type=int, default=60, choices=range(5, 3601), metavar="5-3600")
    parser.add_argument("--once", action="store_true", help="run one reconciliation pass")
    args = parser.parse_args(argv)
    stop = stop if stop is not None else Event()
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    if not get_settings().benefit_enabled:
        logger.info("Benefits lifecycle worker is idle because BENEFIT_ENABLED is false.")
        while not stop.wait(args.interval_seconds):
            pass
        return
    while not stop.is_set():
        try:
            grants, orders, bookings, locations = run_once(args.limit)
        except SQLAlchemyError:
            logger.exception("Benefits lifecycle worker encountered a database error.")
            if args.once:
                raise SystemExit(1) from None
            if stop.wait(5):
                return
            continue
        logger.info(
            "Benefits lifecycle pass: expired_grants=%d cancelled_requests=%d "
            "cancelled_youth_bookings=%d service_locations_reconciled=%d",
            grants,
            orders,
            bookings,
            locations,
        )
        if args.once or stop.wait(args.interval_seconds):
            return


if __name__ == "__main__":
    main()
