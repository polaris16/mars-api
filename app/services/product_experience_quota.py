"""[新增] 按成功生成次数管理产品体验额度和临时成图。"""

import hmac
from uuid import NAMESPACE_URL, uuid5

from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, or_, select

from app.models import (
    BenefitBalance,
    BenefitGrant,
    BenefitPackageItem,
    BenefitServiceOrder,
    BenefitServiceVersion,
    MediaAsset,
    ProductExperiencePreview,
    ProductExperienceRound,
    User,
)
from app.services.benefit_common import (
    BenefitContext,
    BenefitError,
    BenefitKeys,
    active_row,
    conflict,
    flush_unique,
    missing,
    new_row,
    now_utc,
    page_data,
    select_page,
    utc,
)
from app.services.benefit_orders import BenefitOrderService
from app.services.product_experience import (
    authorize_person_photo,
    preview_fingerprint,
    create_preview,
)
from app.services.product_media import CONFIRMED, image_link

AUTO = "automatic"


def _available_balances(ctx, now):
    return (
        select(BenefitBalance, BenefitGrant.valid_until)
        .join(BenefitGrant, BenefitGrant.id == BenefitBalance.grant_id)
        .join(BenefitPackageItem, BenefitPackageItem.id == BenefitBalance.package_item_id)
        .join(BenefitServiceVersion, BenefitServiceVersion.id == BenefitPackageItem.service_version_id)
        .where(
            BenefitBalance.is_del.is_(False),
            BenefitGrant.is_del.is_(False),
            BenefitGrant.status == "claimed",
            BenefitGrant.recipient_user_id == ctx.actor_id,
            BenefitGrant.valid_from <= now,
            BenefitGrant.valid_until > now,
            BenefitPackageItem.is_del.is_(False),
            BenefitServiceVersion.is_del.is_(False),
            BenefitServiceVersion.fulfillment_mode == "online",
            BenefitServiceVersion.online_handler == "product_experience",
        )
    )


def _select_available_balance(ctx, now, *, lock=False):
    balance = BenefitBalance
    stmt = (
        _available_balances(ctx, now)
        .where(balance.reserved_count + balance.used_count < balance.granted_count)
        .order_by(BenefitGrant.valid_until, balance.id)
        .limit(1)
    )
    if lock:
        stmt = stmt.with_for_update(of=balance).execution_options(populate_existing=True)
    return ctx.db.execute(stmt).one_or_none()


def _exhausted(ctx, now):
    return BenefitError(
        409, "benefit_quota_exhausted", "换装权益已无可用次数",
        extra={"quota": jsonable_encoder(_quota(ctx, now))},
    )


def _quota(ctx, now):
    balances = ctx.db.execute(_available_balances(ctx, now).execution_options(populate_existing=True))
    remaining = sum(
        balance.granted_count - balance.used_count - balance.reserved_count
        for balance, _ in balances
    )
    return {"remaining_benefit_count": remaining}


def _preview_query(ctx):
    job = ProductExperiencePreview
    return (
        select(job, MediaAsset)
        .join(ProductExperienceRound, ProductExperienceRound.id == job.round_id)
        .outerjoin(MediaAsset, MediaAsset.id == job.output_asset_id)
        .where(
            ProductExperienceRound.owner_user_id == ctx.actor_id,
            ProductExperienceRound.billing_mode == AUTO,
            ProductExperienceRound.is_del.is_(False),
            job.is_del.is_(False),
            job.generation_options["charge_per_result"].as_boolean().is_(True),
        )
    )


def _expired_execution(job, now):
    return and_(job.status == "processing", job.lease_until <= now)


def _preview_view(job, asset, storage, now):
    view = {"preview_id": job.id, "status": job.status, "error_code": job.error_code}
    if (
        job.status == "processing"
        and utc(job.lease_until) <= now
    ):
        view.update(status="failed", error_code="preview_execution_expired")
    if asset is None or asset.is_del or asset.upload_status not in CONFIRMED or not asset.purge_after:
        return view
    cutoff = utc(asset.purge_after)
    view["output_available_until"] = cutoff
    max_ttl = int((cutoff - now).total_seconds())
    if max_ttl > 0:
        link = image_link(asset, storage, max_ttl=max_ttl)
        link["preview_url"] = link.pop("image_url")
        view.update(link)
    return view


class ProductExperienceService:
    def quota(self, ctx):
        with ctx.db.begin():
            return _quota(ctx, now_utc())

    def photo_authorization(self, ctx, storage, body):
        with ctx.db.begin():
            return authorize_person_photo(ctx, storage, body)

    # [新增] 后端提交阶段只登记请求，生成和最终核销分别执行。
    def submit(self, ctx, storage, idem, body):
        digest = preview_fingerprint(body)
        with ctx.db.begin():
            # 串行化幂等登记，提交后 Worker 才能领取。
            active_row(ctx.db, User, ctx.actor_id, lock=True)
            now = now_utc()
            existing = ctx.db.execute(
                _preview_query(ctx).where(ProductExperiencePreview.idempotency_key == idem)
            ).one_or_none()
            if existing is not None:
                job, asset = existing
                if not hmac.compare_digest(job.request_fingerprint, digest):
                    raise conflict("idempotency_conflict", "该幂等键已用于其他预览")
                return self._view(ctx, storage, job, asset, now)

            selected = _select_available_balance(ctx, now)
            if selected is None:
                raise _exhausted(ctx, now)
            balance, expires_at = selected
            BenefitKeys()
            # [新增] 复用轮次外键承载单个请求。关闭轮次不占用开放轮次唯一位置。
            row = new_row(
                ProductExperienceRound, ctx.actor_id,
                owner_user_id=ctx.actor_id, balance_id=balance.id, billing_mode=AUTO,
                preview_limit=1, expires_at=expires_at, status="completed", closed_at=now,
            )
            ctx.db.add(row)
            flush_unique(ctx.db)
            job = create_preview(ctx, row, idem, body, digest, now)
            return self._view(ctx, storage, job, None, now)

    @staticmethod
    def _view(ctx, storage, job, asset, now):
        return {**_preview_view(job, asset, storage, now), "quota": _quota(ctx, now)}

    def preview(self, ctx, storage, preview_id):
        with ctx.db.begin():
            found = ctx.db.execute(
                _preview_query(ctx).where(ProductExperiencePreview.id == preview_id)
            ).one_or_none()
            if found is None:
                raise missing()
            now = now_utc()
            return self._view(ctx, storage, *found, now)

    def previews(self, ctx, storage, page, size, sort, paginate, status):
        with ctx.db.begin():
            job = ProductExperiencePreview
            query = _preview_query(ctx)
            now = now_utc()
            if status == "failed":
                query = query.where(or_(job.status == status, _expired_execution(job, now)))
            elif status == "processing":
                query = query.where(job.status == status, job.lease_until > now)
            elif status is not None:
                query = query.where(job.status == status)
            if sort == "created_at_asc":
                query = query.order_by(job.created_at.asc(), job.id.asc())
            else:
                query = query.order_by(job.created_at.desc(), job.id.desc())
            rows, page, size, total = select_page(
                ctx.db, query, page, size, paginate_results=paginate, scalar=False
            )
            return page_data([_preview_view(*row, storage, now) for row in rows], page, size, total)


def charge_preview(db, row, preview, now):
    """与单次成图发布在同一个事务扣除权益。"""
    ctx = BenefitContext(db, row.owner_user_id)
    selected = _select_available_balance(ctx, now, lock=True)
    if selected is None:
        raise conflict("benefit_quota_exhausted", "换装权益已无可用次数")
    balance, _ = selected
    row.balance_id = balance.id
    keys = BenefitKeys()
    data = {"round_id": row.id, "preview_id": preview.id, "billing_mode": AUTO}
    order_key = uuid5(NAMESPACE_URL, f"mars:product-experience:auto:{row.id}")
    digest = keys.fingerprint(keys.current, "order-create", data)
    order = new_row(
        BenefitServiceOrder,
        ctx.actor_id,
        balance_id=balance.id,
        requested_by_user_id=ctx.actor_id,
        idempotency_key=order_key,
        request_digest=digest,
        digest_key_version=keys.current,
        request_data=data,
        status="reserved",
        reserved_at=utc(row.created_at),
    )
    db.add(order)
    flush_unique(db)
    BenefitOrderService.record_event(
        ctx, order, order_key, keys.current, digest, "create", None, reserved_delta=1
    )
    order.status, order.version, order.started_at = "in_progress", 2, utc(row.created_at)
    start_key = uuid5(order_key, "start")
    BenefitOrderService.record_event(
        ctx, order, start_key, keys.current, keys.fingerprint(keys.current, "product-start", data),
        "start", "reserved",
    )
    # 发布只增加已使用次数。流水沿用同一事务内成对的占用和核销格式。
    balance.used_count += 1
    balance.updated_at, balance.updated_by = now, ctx.actor_id
    order.status, order.version, order.finished_at = "completed", 3, now
    order.result_ref = f"product_experience_round:{row.id}"
    data = {
        **data,
        "remaining_benefit_count": balance.granted_count - balance.reserved_count - balance.used_count,
    }
    BenefitOrderService.record_event(
        ctx, order, uuid5(order_key, "complete"), keys.current,
        keys.fingerprint(keys.current, "product-complete", data), "complete", "in_progress",
        reserved_delta=-1, used_delta=1, data=data,
    )
