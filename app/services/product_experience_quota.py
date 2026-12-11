"""[新增] 按成功生成次数管理产品体验额度和临时成图。"""

import hmac
from uuid import NAMESPACE_URL, uuid5

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from app.core.config import get_settings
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
    close_round,
    preview_fingerprint,
    queue_preview,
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


def _active_rounds(ctx):
    model = ProductExperienceRound
    return (
        model.owner_user_id == ctx.actor_id,
        model.billing_mode == AUTO,
        model.status == "open",
        model.is_del.is_(False),
    )


def _quota(ctx, now):
    model = ProductExperienceRound
    balances = ctx.db.execute(
        _available_balances(ctx, now)
        .add_columns(model)
        .outerjoin(
            model,
            (model.balance_id == BenefitBalance.id)
            & (model.expires_at > now)
            & (model.owner_user_id == ctx.actor_id)
            & (model.billing_mode == AUTO)
            & (model.status == "open")
            & model.is_del.is_(False),
        )
        .execution_options(populate_existing=True)
    )
    remaining = 0
    current = None
    for balance, _, round_row in balances:
        remaining += balance.granted_count - balance.used_count - balance.reserved_count
        if round_row is not None:
            current = round_row
            remaining += 1
    return {
        "remaining_benefit_count": remaining,
        "preview_limit": (
            current.preview_limit if current else get_settings().product_experience_preview_limit
        ),
        "preview_used": current.preview_used if current else 0,
        "preview_pending": current.preview_reserved if current else 0,
        "preview_remaining": (
            current.preview_limit - current.preview_used - current.preview_reserved if current
            else None
        ),
        "round_expires_at": utc(current.expires_at) if current else None,
    }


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
        )
    )


def _preview_view(job, asset, storage, now):
    view = {"preview_id": job.id, "status": job.status, "error_code": job.error_code}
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


class ProductExperienceQuotaService:
    def quota(self, ctx):
        with ctx.db.begin():
            return _quota(ctx, now_utc())

    def photo_authorization(self, ctx, storage, body):
        with ctx.db.begin():
            return authorize_person_photo(ctx, storage, body)

    def submit(self, ctx, storage, idem, body):
        digest = preview_fingerprint(body)
        with ctx.db.begin():
            # 用户锁覆盖跨轮次幂等查询及首次开轮，Worker 按轮次再锁余额。
            active_row(ctx.db, User, ctx.actor_id, lock=True)
            now = now_utc()
            existing = ctx.db.execute(
                _preview_query(ctx).where(ProductExperiencePreview.idempotency_key == idem)
            ).one_or_none()
            if existing is not None:
                job, asset = existing
                if not hmac.compare_digest(job.request_fingerprint, digest):
                    raise conflict("idempotency_conflict", "该幂等键已用于其他预览")
                return {**_preview_view(job, asset, storage, now), "quota": _quota(ctx, now)}, False

            row = ctx.db.scalar(
                select(ProductExperienceRound)
                .where(*_active_rounds(ctx))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            now = now_utc()
            if row is not None and utc(row.expires_at) <= now:
                close_round(ctx.db, row, "expired", now, ctx.actor_id)
                ctx.db.flush()
                row = None
            if row is None:
                row = self._open_round(ctx, now)
            if row.preview_used + row.preview_reserved == row.preview_limit:
                raise BenefitError(
                    409, "preview_slots_pending", "本轮剩余名额正在生成，请等待结果",
                    extra={"quota": jsonable_encoder(_quota(ctx, now))},
                )
            job = queue_preview(ctx, row, idem, body, digest, now)
            return {**_preview_view(job, None, storage, now), "quota": _quota(ctx, now)}, True

    @staticmethod
    def _open_round(ctx, now):
        balance = BenefitBalance
        selected = ctx.db.execute(
            _available_balances(ctx, now)
            .where(balance.reserved_count + balance.used_count < balance.granted_count)
            .order_by(BenefitGrant.valid_until, balance.id)
            .limit(1)
            .with_for_update(of=balance)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if selected is None:
            raise BenefitError(
                409, "benefit_quota_exhausted", "换装权益已无可用次数",
                extra={"quota": jsonable_encoder(_quota(ctx, now))},
            )
        balance_row, expires_at = selected
        # 提交任务前验证核销流水所需的密钥配置。
        BenefitKeys()
        balance_row.reserved_count += 1
        balance_row.updated_at, balance_row.updated_by = now, ctx.actor_id
        row = new_row(
            ProductExperienceRound,
            ctx.actor_id,
            owner_user_id=ctx.actor_id,
            balance_id=balance_row.id,
            billing_mode=AUTO,
            preview_limit=get_settings().product_experience_preview_limit,
            expires_at=expires_at,
        )
        ctx.db.add(row)
        flush_unique(ctx.db)
        return row

    def preview(self, ctx, storage, preview_id):
        with ctx.db.begin():
            found = ctx.db.execute(
                _preview_query(ctx).where(ProductExperiencePreview.id == preview_id)
            ).one_or_none()
            if found is None:
                raise missing()
            now = now_utc()
            return {**_preview_view(*found, storage, now), "quota": _quota(ctx, now)}

    def previews(self, ctx, storage, page, size, sort, paginate, status):
        with ctx.db.begin():
            job = ProductExperiencePreview
            query = _preview_query(ctx)
            if status is not None:
                query = query.where(job.status == status)
            if sort == "created_at_asc":
                query = query.order_by(job.created_at.asc(), job.id.asc())
            else:
                query = query.order_by(job.created_at.desc(), job.id.desc())
            rows, page, size, total = select_page(
                ctx.db, query, page, size, paginate_results=paginate, scalar=False
            )
            now = now_utc()
            return page_data([_preview_view(*row, storage, now) for row in rows], page, size, total)


def settle_automatic_round(db, row, preview, now):
    """将预占转为核销，与达标任务及其成图在同一个事务提交。"""
    ctx = BenefitContext(db, row.owner_user_id)
    balance = db.get(BenefitBalance, row.balance_id, with_for_update=True, populate_existing=True)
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
    balance.reserved_count -= 1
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
    close_round(db, row, "completed", now, ctx.actor_id)
