"""Reconcile enterprise service-location visibility with youth-partner benefits."""

from sqlalchemy import and_, func, or_, select

from app.models import (
    BenefitBalance,
    BenefitGrant,
    BenefitIssueRequest,
    BenefitPackageItem,
    BenefitPurchaseBatch,
    BenefitServiceOrder,
    BenefitServiceVersion,
    Enterprise,
    ServiceLocation,
)
from app.services.benefit_common import now_utc, stamp, utc


def _live_service_rights(enterprise_id, now):
    issued_unit_count = (
        select(func.count(BenefitGrant.id))
        .select_from(BenefitGrant)
        .join(BenefitIssueRequest, BenefitIssueRequest.id == BenefitGrant.issue_request_id)
        .where(
            BenefitIssueRequest.purchase_batch_id == BenefitPurchaseBatch.id,
            BenefitGrant.is_del.is_(False),
            or_(
                BenefitGrant.status == "claimed",
                (BenefitGrant.status == "issued") & (BenefitGrant.claim_expires_at > now),
            ),
        )
        .correlate(BenefitPurchaseBatch)
        .scalar_subquery()
    )

    active_unissued_purchase = (
        select(BenefitPurchaseBatch.id)
        .join(BenefitPackageItem, BenefitPackageItem.package_id == BenefitPurchaseBatch.package_id)
        .join(
            BenefitServiceVersion,
            BenefitServiceVersion.id == BenefitPackageItem.service_version_id,
        )
        .join(Enterprise, Enterprise.id == BenefitPurchaseBatch.enterprise_id)
        .where(
            BenefitPurchaseBatch.enterprise_id == enterprise_id,
            BenefitPurchaseBatch.is_del.is_(False),
            BenefitPurchaseBatch.status == "active",
            BenefitPurchaseBatch.issue_until > now,
            BenefitPurchaseBatch.service_valid_from <= now,
            BenefitPurchaseBatch.service_valid_until > now,
            BenefitPurchaseBatch.purchased_units > issued_unit_count,
            BenefitPackageItem.is_del.is_(False),
            BenefitServiceVersion.is_del.is_(False),
            BenefitServiceVersion.appointment_handler == "youth_partner",
            Enterprise.status == "active",
            Enterprise.is_del.is_(False),
        )
        .exists()
    )

    unclaimed_grant = (
        select(BenefitGrant.id)
        .select_from(BenefitGrant)
        .join(BenefitIssueRequest, BenefitIssueRequest.id == BenefitGrant.issue_request_id)
        .join(BenefitPurchaseBatch, BenefitPurchaseBatch.id == BenefitIssueRequest.purchase_batch_id)
        .join(BenefitPackageItem, BenefitPackageItem.package_id == BenefitPurchaseBatch.package_id)
        .join(
            BenefitServiceVersion,
            BenefitServiceVersion.id == BenefitPackageItem.service_version_id,
        )
        .join(Enterprise, Enterprise.id == BenefitPurchaseBatch.enterprise_id)
        .where(
            BenefitPurchaseBatch.enterprise_id == enterprise_id,
            BenefitPurchaseBatch.service_valid_from <= now,
            BenefitPurchaseBatch.service_valid_until > now,
            BenefitGrant.status == "issued",
            BenefitGrant.claim_expires_at > now,
            BenefitGrant.is_del.is_(False),
            BenefitPackageItem.is_del.is_(False),
            BenefitServiceVersion.is_del.is_(False),
            BenefitServiceVersion.appointment_handler == "youth_partner",
            Enterprise.status == "active",
            Enterprise.is_del.is_(False),
        )
        .exists()
    )

    claimed_balance = (
        select(BenefitBalance.id)
        .select_from(BenefitBalance)
        .join(BenefitGrant, BenefitGrant.id == BenefitBalance.grant_id)
        .join(BenefitIssueRequest, BenefitIssueRequest.id == BenefitGrant.issue_request_id)
        .join(BenefitPurchaseBatch, BenefitPurchaseBatch.id == BenefitIssueRequest.purchase_batch_id)
        .join(BenefitPackageItem, BenefitPackageItem.id == BenefitBalance.package_item_id)
        .join(
            BenefitServiceVersion,
            BenefitServiceVersion.id == BenefitPackageItem.service_version_id,
        )
        .join(Enterprise, Enterprise.id == BenefitPurchaseBatch.enterprise_id)
        .where(
            BenefitPurchaseBatch.enterprise_id == enterprise_id,
            BenefitGrant.status == "claimed",
            BenefitGrant.valid_from <= now,
            BenefitGrant.valid_until > now,
            BenefitBalance.granted_count > BenefitBalance.used_count,
            BenefitBalance.is_del.is_(False),
            BenefitGrant.is_del.is_(False),
            BenefitPackageItem.is_del.is_(False),
            BenefitServiceVersion.is_del.is_(False),
            BenefitServiceVersion.appointment_handler == "youth_partner",
            Enterprise.status == "active",
            Enterprise.is_del.is_(False),
        )
        .exists()
    )

    active_service = (
        select(BenefitServiceOrder.id)
        .select_from(BenefitServiceOrder)
        .join(BenefitBalance, BenefitBalance.id == BenefitServiceOrder.balance_id)
        .join(BenefitGrant, BenefitGrant.id == BenefitBalance.grant_id)
        .join(BenefitIssueRequest, BenefitIssueRequest.id == BenefitGrant.issue_request_id)
        .join(BenefitPurchaseBatch, BenefitPurchaseBatch.id == BenefitIssueRequest.purchase_batch_id)
        .join(BenefitPackageItem, BenefitPackageItem.id == BenefitBalance.package_item_id)
        .join(
            BenefitServiceVersion,
            BenefitServiceVersion.id == BenefitPackageItem.service_version_id,
        )
        .join(Enterprise, Enterprise.id == BenefitPurchaseBatch.enterprise_id)
        .where(
            BenefitPurchaseBatch.enterprise_id == enterprise_id,
            BenefitServiceOrder.status.in_(("reserved", "in_progress")),
            BenefitServiceOrder.is_del.is_(False),
            BenefitBalance.is_del.is_(False),
            BenefitGrant.is_del.is_(False),
            BenefitPackageItem.is_del.is_(False),
            BenefitServiceVersion.is_del.is_(False),
            BenefitServiceVersion.appointment_handler == "youth_partner",
            Enterprise.is_del.is_(False),
        )
        .exists()
    )
    return or_(active_unissued_purchase, unclaimed_grant, claimed_balance, active_service)


def lock_enterprise_service_locations(db, enterprise_id: int, additional_ids=()):
    owned = and_(
        ServiceLocation.enterprise_id == enterprise_id,
        ServiceLocation.source_type == "enterprise",
        ServiceLocation.service_type == "benefit",
        ServiceLocation.is_del.is_(False),
    )
    return list(db.scalars(
        select(ServiceLocation)
        .where(or_(owned, ServiceLocation.id.in_(list(additional_ids))))
        .order_by(ServiceLocation.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ))


def reconcile_enterprise_service_locations(db, enterprise_id: int, actor_id: int | None = None, now=None):
    """Idempotently set all enterprise benefit locations from the live-rights predicate.

    Caller must hold an active transaction. Locking the enterprise row serializes this update
    with purchase activation/closure and service completion.
    """
    now = now or now_utc()
    enterprise = db.scalar(
        select(Enterprise)
        .where(Enterprise.id == enterprise_id)
        .with_for_update()
    )
    if enterprise is None:
        return 0
    # The caller may have just changed the purchase, order, or location in this transaction.
    db.flush()
    has_live_rights = bool(db.scalar(select(_live_service_rights(enterprise_id, now))))
    rows = lock_enterprise_service_locations(db, enterprise_id)
    changed = 0
    for row in rows:
        should_be_open = bool(row.owner_enabled and row.platform_enabled and has_live_rights)
        if row.is_open == should_be_open:
            continue
        row.is_open = should_be_open
        stamp(row, actor_id)
        changed += 1
    return changed


def reconcile_due_service_locations(db, limit: int = 100) -> int:
    """Catch future service starts and expirations missed by event-triggered reconciliation."""
    now = now_utc()
    # Only select enterprises whose saved state differs from the same SQL eligibility predicate.
    # 直接关联外层地点的企业 ID，避免子查询内企业表遮蔽外层企业引用。
    expected_open = (
        _live_service_rights(ServiceLocation.enterprise_id, now)
        & ServiceLocation.owner_enabled.is_(True)
        & ServiceLocation.platform_enabled.is_(True)
    )
    # End the read transaction before opening one transaction per enterprise below.
    with db.begin():
        candidates = list(
            db.scalars(
                select(ServiceLocation.enterprise_id)
                .where(
                    ServiceLocation.source_type == "enterprise",
                    ServiceLocation.service_type == "benefit",
                    ServiceLocation.is_del.is_(False),
                    ServiceLocation.enterprise_id.is_not(None),
                    ServiceLocation.is_open.is_distinct_from(expected_open),
                )
                .distinct()
                .order_by(ServiceLocation.enterprise_id)
                .limit(limit)
            )
        )
    changed = 0
    for enterprise_id in candidates:
        with db.begin():
            changed += reconcile_enterprise_service_locations(db, enterprise_id, now=now)
    return changed


def enterprise_id_for_grant(db, grant_id: int) -> int | None:
    return db.scalar(
        select(BenefitPurchaseBatch.enterprise_id)
        .join(BenefitIssueRequest, BenefitIssueRequest.purchase_batch_id == BenefitPurchaseBatch.id)
        .join(BenefitGrant, BenefitGrant.issue_request_id == BenefitIssueRequest.id)
        .where(BenefitGrant.id == grant_id)
    )
