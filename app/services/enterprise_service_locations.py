"""Shared service location catalog, owner management and grant bindings."""

import json
import unicodedata

from sqlalchemy import func, or_, select

from app.core.config import get_settings
from app.models import (
    BenefitBatchContact,
    BenefitGrant,
    BenefitGrantServiceLocation,
    BenefitIssueRequest,
    BenefitServiceOrder,
    Enterprise,
    ServiceLocation,
    YouthPartnerBooking,
)
from app.services.benefit_common import (
    BenefitKeys,
    BenefitError,
    active_row,
    conflict,
    forbidden,
    missing,
    new_row,
    page_data,
    select_page,
    stamp,
    utc,
)
from app.services.service_location_lifecycle import lock_enterprise_service_locations, reconcile_enterprise_service_locations
from app.services.benefit_common import now_utc
from app.services.benefit_catalog import scoped_purchase
from app.services.service_location_changes import (
    lock_location_change_resources,
    suspend_invalid_future_bookings,
)


PRIVATE_PURPOSE = "benefit-location"


def _private(keys: BenefitKeys, row: ServiceLocation) -> dict:
    return json.loads(keys.open(row.crypto_key_version, PRIVATE_PURPOSE, row.address_ciphertext))


def _view(row: ServiceLocation, keys: BenefitKeys, *, management=False) -> dict:
    view = {
        "location_id": row.id,
        "source_type": row.source_type,
        "enterprise_id": row.enterprise_id,
        "service_type": row.service_type,
        "name": row.name,
        "area_code": row.area_code,
        "time_zone": row.time_zone,
        **_private(keys, row),
        "is_open": row.is_open,
        "owner_enabled": row.owner_enabled,
        "platform_enabled": row.platform_enabled,
        "weekly_opening_hours": row.weekly_opening_hours,
        "holiday_opening_overrides": row.holiday_opening_overrides,
        "temporary_closures": row.temporary_closures,
        "sort_order": row.sort_order,
    }
    if management:
        view["supervision_reason"] = row.supervision_reason
        view["supervision_updated_at"] = (
            utc(row.supervision_updated_at) if row.supervision_updated_at else None
        )
    return view


def _store_private(row: ServiceLocation, keys: BenefitKeys, address: str, arrival_notes: str | None):
    row.crypto_key_version = keys.current
    row.address_ciphertext = keys.seal(
        keys.current,
        PRIVATE_PURPOSE,
        json.dumps({"address": address, "arrival_notes": arrival_notes}),
    )


def _owned_locations(enterprise_id: int | None):
    return select(ServiceLocation).where(
        ServiceLocation.enterprise_id == enterprise_id,
        ServiceLocation.source_type == ("enterprise" if enterprise_id is not None else "operator"),
        ServiceLocation.is_del.is_(False),
    )


def _authorize_owner(ctx, enterprise_id: int | None, *, lock=False):
    if enterprise_id is None:
        ctx.require_platform("admin", "ops")
    else:
        ctx.enterprise(enterprise_id, "admin", "issuer", lock=lock)


def _normalized_location_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _location_identity(name: str, address: str) -> tuple[str, str]:
    return _normalized_location_text(name), _normalized_location_text(address)


def is_location_relocation(previous_address: str, address: str, change_kind: str | None) -> bool:
    """实际地址变化默认按迁址处理，重复提交同一地址或格式修正不会重复取消预约。"""
    return (
        change_kind != "correction"
        and _normalized_location_text(previous_address) != _normalized_location_text(address)
    )


def lock_location_identity_scope(ctx, enterprise_id):
    # 企业行锁序列化本企业地点写入；运营地点没有所属企业，使用事务级目录锁。
    if enterprise_id is None and ctx.db.get_bind().dialect.name == "postgresql":
        ctx.db.execute(select(func.pg_advisory_xact_lock(0x4D415253, 1)))


def ensure_unique_location(ctx, enterprise_id, service_type, name, address, keys, exclude_id=None):
    """调用方持有地点所属维护主体的写锁；地址解密仅用于低频管理操作。"""
    identity = _location_identity(name, address)
    stmt = _owned_locations(enterprise_id).where(ServiceLocation.service_type == service_type)
    if exclude_id is not None:
        stmt = stmt.where(ServiceLocation.id != exclude_id)
    for row in ctx.db.scalars(stmt.order_by(ServiceLocation.id)):
        if _normalized_location_text(row.name) != identity[0]:
            continue
        if _location_identity(row.name, _private(keys, row)["address"]) == identity:
            raise conflict("service_location_duplicate", f"该地点已登记（地点 ID {row.id}），请使用已有地点")


def enforce_enterprise_location_limit(ctx, enterprise_id: int, additional: int):
    """调用方需持有企业行锁，关闭地点仍占用名额。"""
    if additional <= 0:
        return
    count = ctx.db.scalar(select(func.count()).select_from(_owned_locations(enterprise_id).subquery())) or 0
    limit = get_settings().benefit_enterprise_service_location_limit
    if count + additional > limit:
        raise conflict("enterprise_location_limit_exceeded", f"企业服务地点数量上限为 {limit} 个")


def list_enterprise_locations(
    ctx, enterprise_id: int, page: int, size: int, service_type: str | None = None
) -> dict:
    return _list_owned_locations(ctx, enterprise_id, page, size, service_type)


def list_operator_locations(ctx, page, size, service_type=None, is_open=None) -> dict:
    return _list_owned_locations(ctx, None, page, size, service_type, is_open)


def _list_owned_locations(ctx, enterprise_id, page, size, service_type, is_open=None):
    with ctx.db.begin():
        _authorize_owner(ctx, enterprise_id)
        stmt = _owned_locations(enterprise_id)
        if service_type is not None:
            stmt = stmt.where(ServiceLocation.service_type == service_type)
        if is_open is not None:
            stmt = stmt.where(ServiceLocation.is_open.is_(is_open))
        total = ctx.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = ctx.db.scalars(
            stmt.order_by(ServiceLocation.service_type, ServiceLocation.sort_order, ServiceLocation.id)
            .offset((page - 1) * size)
            .limit(size)
        )
        keys = BenefitKeys()
        return page_data([_view(row, keys, management=True) for row in rows], page, size, total)


def _supervised_locations():
    return (
        select(ServiceLocation, Enterprise.display_name)
        .join(Enterprise, Enterprise.id == ServiceLocation.enterprise_id)
        .where(
            ServiceLocation.source_type == "enterprise",
            ServiceLocation.is_del.is_(False),
            Enterprise.is_del.is_(False),
        )
    )


def _supervision_view(row, enterprise_name, keys):
    return {
        **_view(row, keys, management=True),
        "enterprise_name": enterprise_name,
        "supervision_updated_by": row.supervision_updated_by,
    }


def list_supervised_locations(ctx, page, size, enterprise_id, service_type, is_open, platform_enabled):
    with ctx.db.begin():
        ctx.require_platform("admin", "ops")
        stmt = _supervised_locations()
        if enterprise_id is not None:
            stmt = stmt.where(ServiceLocation.enterprise_id == enterprise_id)
        if service_type is not None:
            stmt = stmt.where(ServiceLocation.service_type == service_type)
        if is_open is not None:
            stmt = stmt.where(ServiceLocation.is_open.is_(is_open))
        if platform_enabled is not None:
            stmt = stmt.where(ServiceLocation.platform_enabled.is_(platform_enabled))
        stmt = stmt.order_by(ServiceLocation.enterprise_id, ServiceLocation.sort_order, ServiceLocation.id)
        rows, page, size, total = select_page(ctx.db, stmt, page, size, paginate_results=True, scalar=False)
        keys = BenefitKeys()
        return page_data([_supervision_view(row, name, keys) for row, name in rows], page, size, total)


def read_supervised_location(ctx, location_id):
    with ctx.db.begin():
        ctx.require_platform("admin", "ops")
        record = ctx.db.execute(_supervised_locations().where(ServiceLocation.id == location_id)).one_or_none()
        if record is None:
            raise missing()
        row, enterprise_name = record
        return _supervision_view(row, enterprise_name, BenefitKeys())


def update_location_supervision(ctx, location_id, body):
    """平台监管状态独立于企业启闭开关和权益生命周期。"""
    with ctx.db.begin():
        ctx.require_platform("admin", "ops")
        enterprise_id = ctx.db.scalar(
            _supervised_locations().where(ServiceLocation.id == location_id)
            .with_only_columns(ServiceLocation.enterprise_id)
        )
        if enterprise_id is None:
            raise missing()
        now = now_utc()
        resources = lock_location_change_resources(ctx.db, location_id, now)
        enterprise = active_row(ctx.db, Enterprise, enterprise_id, lock=True)
        ctx.require_platform("admin", "ops")
        lock_enterprise_service_locations(ctx.db, enterprise_id, [location_id])
        row = ctx.db.scalar(
            _owned_locations(enterprise_id).where(ServiceLocation.id == location_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if row is None:
            raise missing()
        if row.platform_enabled == body.platform_enabled and row.supervision_reason == body.reason:
            return _supervision_view(row, enterprise.display_name, BenefitKeys())
        now = now_utc()
        row.platform_enabled = body.platform_enabled
        row.supervision_reason = body.reason
        row.supervision_updated_at = now
        row.supervision_updated_by = ctx.actor_id
        if not row.platform_enabled:
            row.is_open = False
        stamp(row, ctx.actor_id)
        # 解除监管仍须满足企业启用和权益生命周期；状态与预约变更同事务提交。
        reconcile_enterprise_service_locations(ctx.db, enterprise_id, ctx.actor_id, now=now)
        if not row.platform_enabled:
            suspend_invalid_future_bookings(
                ctx, row, "location_platform_suspended",
                "服务地点已被平台暂停，原预约需要重新选择时间和地点", now, resources,
            )
        return _supervision_view(row, enterprise.display_name, BenefitKeys())


def available_locations(ctx, enterprise_id: int, service_type: str, page: int, size: int) -> dict:
    with ctx.db.begin():
        ctx.enterprise(enterprise_id, "admin", "issuer", "support")
        stmt = select(ServiceLocation).where(
            ServiceLocation.service_type == service_type,
            ServiceLocation.is_open.is_(True),
            ServiceLocation.is_del.is_(False),
            or_(
                ServiceLocation.source_type == "operator",
                ServiceLocation.enterprise_id == enterprise_id,
            ),
        )
        total = ctx.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = ctx.db.scalars(
            stmt
            .order_by(ServiceLocation.source_type, ServiceLocation.sort_order, ServiceLocation.id)
            .offset((page - 1) * size)
            .limit(size)
        )
        keys = BenefitKeys()
        return page_data([_view(row, keys) for row in rows], page, size, total)


def partner_available_locations(ctx, page, size, starts_at=None, ends_at=None):
    from app.services.youth_partner_profiles import partner_for_user
    from app.services.youth_partner_schedule import location_open_windows

    if (starts_at is None) != (ends_at is None) or (
        starts_at is not None and utc(starts_at) >= utc(ends_at)
    ):
        raise BenefitError(422, "invalid_schedule_window", "须提供完整有效的起止时间")
    with ctx.db.begin():
        ctx.require_platform("provider")
        partner = partner_for_user(ctx)
        if partner.status != "approved":
            raise missing()
        stmt = select(ServiceLocation).where(
            ServiceLocation.service_type == "benefit", ServiceLocation.is_open.is_(True),
            ServiceLocation.is_del.is_(False), ServiceLocation.area_code.in_(partner.service_area_codes),
        ).order_by(ServiceLocation.sort_order, ServiceLocation.id)
        if starts_at is None:
            total = ctx.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
            rows = list(ctx.db.scalars(stmt.offset((page - 1) * size).limit(size)))
        else:
            start, end = utc(starts_at), utc(ends_at)
            if (end - start).total_seconds() > 86400:
                raise BenefitError(422, "invalid_schedule_window", "地点筛选时段最多 24 小时")
            matches = [row for row in ctx.db.scalars(stmt)
                       if any(a <= start and end <= b for a, b in location_open_windows(row, start, end))]
            total = len(matches)
            rows = matches[(page - 1) * size:page * size]
        keys = BenefitKeys()
        return page_data([_view(row, keys) for row in rows], page, size, total)


def read_enterprise_location(ctx, enterprise_id: int, location_id: int) -> dict:
    return _read_owned_location(ctx, enterprise_id, location_id)


def read_operator_location(ctx, location_id: int) -> dict:
    return _read_owned_location(ctx, None, location_id)


def _read_owned_location(ctx, enterprise_id, location_id):
    with ctx.db.begin():
        _authorize_owner(ctx, enterprise_id)
        row = ctx.db.scalar(
            _owned_locations(enterprise_id).where(ServiceLocation.id == location_id)
        )
        if row is None:
            raise missing()
        return _view(row, BenefitKeys(), management=True)


def create_enterprise_location(ctx, enterprise_id: int, body) -> dict:
    return _create_owned_location(ctx, enterprise_id, body)


def create_operator_location(ctx, body) -> dict:
    return _create_owned_location(ctx, None, body)


def _create_owned_location(ctx, enterprise_id, body):
    with ctx.db.begin():
        _authorize_owner(ctx, enterprise_id, lock=True)
        lock_location_identity_scope(ctx, enterprise_id)
        if enterprise_id is not None:
            enforce_enterprise_location_limit(ctx, enterprise_id, 1)
        keys = BenefitKeys()
        ensure_unique_location(ctx, enterprise_id, body.service_type, body.name, body.address, keys)
        row = new_row(
            ServiceLocation,
            ctx.actor_id,
            source_type="enterprise" if enterprise_id is not None else "operator",
            enterprise_id=enterprise_id,
            service_type=body.service_type,
            name=body.name,
            area_code=body.area_code,
            time_zone=body.time_zone,
            sort_order=body.sort_order,
            crypto_key_version=keys.current,
            address_ciphertext=b"",
            **body.model_dump(mode="json", include={
                "weekly_opening_hours", "holiday_opening_overrides", "temporary_closures",
            }),
        )
        _store_private(row, keys, body.address, body.arrival_notes)
        ctx.db.add(row)
        ctx.db.flush()
        if enterprise_id is not None:
            reconcile_enterprise_service_locations(ctx.db, enterprise_id, ctx.actor_id)
        return _view(row, keys, management=True)


def update_enterprise_location(ctx, enterprise_id: int, location_id: int, body) -> dict:
    return _update_owned_location(ctx, enterprise_id, location_id, body)


def update_operator_location(ctx, location_id: int, body) -> dict:
    return _update_owned_location(ctx, None, location_id, body)


def _update_owned_location(ctx, enterprise_id, location_id, body):
    with ctx.db.begin():
        _authorize_owner(ctx, enterprise_id)
        stmt = _owned_locations(enterprise_id).where(ServiceLocation.id == location_id)
        if ctx.db.scalar(stmt.with_only_columns(ServiceLocation.id)) is None:
            raise missing()
        now = now_utc()
        lock_resources = lock_location_change_resources(ctx.db, location_id, now)
        _authorize_owner(ctx, enterprise_id, lock=True)
        lock_location_identity_scope(ctx, enterprise_id)
        if enterprise_id is not None:
            # 生命周期重算也会锁同企业的地点，首次即按主键顺序锁定。
            lock_enterprise_service_locations(ctx.db, enterprise_id, [location_id])
        row = ctx.db.scalar(
            stmt.with_for_update().execution_options(populate_existing=True)
        )
        if row is None:
            raise missing()
        changes = body.model_dump(exclude_unset=True, mode="json")
        keys = BenefitKeys()
        private = _private(keys, row)
        name = changes.get("name", row.name)
        address = changes.get("address", private["address"])
        relocated = is_location_relocation(private["address"], address, changes.pop("address_change_kind", None))
        if _location_identity(name, address) != _location_identity(row.name, private["address"]):
            ensure_unique_location(ctx, enterprise_id, row.service_type, name, address, keys, exclude_id=row.id)
        if "address" in changes:
            private["address"] = changes.pop("address")
        if "arrival_notes" in changes:
            private["arrival_notes"] = changes.pop("arrival_notes")
        if "time_zone" in changes:
            from app.schemas.youth_partners import zone_for

            zone_for(changes["time_zone"])
        owner_enabled_changed = "is_open" in changes and changes["is_open"] != row.owner_enabled
        if "is_open" in changes:
            row.owner_enabled = changes.pop("is_open")
        schedule_fields = {
            "area_code",
            "time_zone",
            "weekly_opening_hours",
            "holiday_opening_overrides",
            "temporary_closures",
        }
        availability_changed = bool(schedule_fields.intersection(changes)) or owner_enabled_changed or relocated
        area_changed = changes.get("area_code", row.area_code) != row.area_code
        for field in ("weekly_opening_hours", "holiday_opening_overrides", "temporary_closures"):
            if field in changes and changes[field] is not None:
                setattr(row, field, changes[field])
                changes.pop(field)
        for field, value in changes.items():
            setattr(row, field, value)
        if enterprise_id is None:
            row.is_open = row.owner_enabled and row.platform_enabled
        _store_private(row, keys, private["address"], private.get("arrival_notes"))
        stamp(row, ctx.actor_id)
        # 兼容期关联行仍有地点字段副本；与主表在同一事务内同步，预约继续引用关联行 ID。
        bindings = ctx.db.scalars(
            select(BenefitGrantServiceLocation).where(
                BenefitGrantServiceLocation.location_id == row.id,
                BenefitGrantServiceLocation.is_del.is_(False),
            )
        )
        for binding in bindings:
            binding.name = row.name
            binding.area_code = row.area_code
            binding.time_zone = row.time_zone
            binding.address_ciphertext = row.address_ciphertext
            binding.crypto_key_version = row.crypto_key_version
            stamp(binding, ctx.actor_id)
        ctx.db.flush()
        if availability_changed:
            if enterprise_id is not None:
                reconcile_enterprise_service_locations(ctx.db, enterprise_id, ctx.actor_id, now=now)
            reason_code = "location_closed" if not row.owner_enabled else "location_schedule_changed"
            reason_text = (
                "服务地点已关闭，原预约需要重新选择时间和地点"
                if reason_code == "location_closed"
                else "服务地点开放时段已调整，原预约时间不再可用"
            )
            if area_changed and reason_code != "location_closed":
                reason_code = "location_area_changed"
                reason_text = "服务地点服务区域已调整，原预约需要重新选择"
            if relocated:
                reason_code = "location_relocated"
                reason_text = "服务地点已迁址，原预约需要重新选择时间和地点"
            suspend_invalid_future_bookings(
                ctx, row, reason_code, reason_text, now, lock_resources, force=relocated
            )
        return _view(row, keys, management=True)


def grant_location_scope(ctx, enterprise_id, grant_id, *, lock=False):
    _, member = ctx.enterprise(enterprise_id, "admin", "issuer", "support", lock=lock)
    grant = active_row(ctx.db, BenefitGrant, grant_id)
    issue = active_row(ctx.db, BenefitIssueRequest, grant.issue_request_id)
    batch = scoped_purchase(ctx.db, issue.purchase_batch_id, enterprise_id, lock=lock)
    if lock:
        grant = active_row(ctx.db, BenefitGrant, grant_id, lock=True)
    contact = ctx.db.get(BenefitBatchContact, (batch.id, member.id), populate_existing=lock)
    if (
        member.role != "admin"
        and issue.issued_by_user_id != ctx.actor_id
        and (contact is None or contact.is_del)
    ):
        raise forbidden()
    return member, grant


def lock_grant_location_change(ctx, enterprise_id, grant_id):
    """先锁预约服务者及余额，再锁企业、采购批次、发放记录。"""
    grant_location_scope(ctx, enterprise_id, grant_id)
    query = select(BenefitGrantServiceLocation).where(
        BenefitGrantServiceLocation.grant_id == grant_id,
        BenefitGrantServiceLocation.is_del.is_(False),
    )
    initial_ids = list(ctx.db.scalars(query.with_only_columns(BenefitGrantServiceLocation.id)))
    changed_at = now_utc()
    resources = lock_location_change_resources(ctx.db, None, changed_at, initial_ids)
    member, grant = grant_location_scope(ctx, enterprise_id, grant_id, lock=True)
    if grant.status not in ("issued", "claimed"):
        raise conflict("benefit_location_unavailable", "当前权益发放记录不可维护服务地点")
    # 等待企业/发放记录锁期间可能有其他地点绑定变更，使用锁后的关联清单。
    existing = list(ctx.db.scalars(query.execution_options(populate_existing=True)))
    return member, grant, existing, changed_at, resources


def bind_grant_locations(ctx, enterprise_id: int, grant_id: int, body) -> list[dict]:
    with ctx.db.begin():
        _, _, existing, changed_at, resources = lock_grant_location_change(ctx, enterprise_id, grant_id)
        requested_ids = [item.service_location_id for item in body.items]
        existing_location_ids = {row.location_id for row in existing}
        master_ids = set(requested_ids) | existing_location_ids
        locations = list(
            ctx.db.scalars(
                select(ServiceLocation)
                .where(
                    ServiceLocation.id.in_(master_ids) if master_ids else False,
                )
                .order_by(ServiceLocation.id).with_for_update().execution_options(populate_existing=True)
            )
        )
        # 整组保存时允许保留已关闭的既有绑定。首次绑定仍须选择开放地点。
        location_by_id = {
            row.id: row for row in locations
            if row.id in requested_ids
            and row.service_type == "benefit"
            and not row.is_del
            and (row.is_open or row.id in existing_location_ids)
            and (row.source_type == "operator" or row.enterprise_id == enterprise_id)
        }
        if set(location_by_id) != set(requested_ids):
            raise conflict("benefit_location_unavailable", "地点不存在、已关闭或不可用于该企业")

        old_rows = list(
            ctx.db.scalars(
                select(BenefitGrantServiceLocation)
                .where(
                    BenefitGrantServiceLocation.grant_id == grant_id,
                    BenefitGrantServiceLocation.is_del.is_(False),
                )
                .order_by(BenefitGrantServiceLocation.id).with_for_update().execution_options(populate_existing=True)
            )
        )
        unchanged = {row.location_id: row for row in old_rows}
        keys = BenefitKeys()
        result = []
        changed_binding_ids = []
        for item in body.items:
            location = location_by_id[item.service_location_id]
            row = unchanged.pop(item.service_location_id, None)
            if row is None:
                row = new_row(
                    BenefitGrantServiceLocation,
                    ctx.actor_id,
                    grant_id=grant_id,
                    location_id=location.id,
                    name=location.name,
                    area_code=location.area_code,
                    time_zone=location.time_zone,
                    address_ciphertext=location.address_ciphertext,
                    crypto_key_version=location.crypto_key_version,
                    travel_before_minutes=item.travel_before_minutes,
                    travel_after_minutes=item.travel_after_minutes,
                    sort_order=item.sort_order,
                )
                ctx.db.add(row)
            else:
                if (
                    row.travel_before_minutes != item.travel_before_minutes
                    or row.travel_after_minutes != item.travel_after_minutes
                ):
                    changed_binding_ids.append(row.id)
                row.travel_before_minutes = item.travel_before_minutes
                row.travel_after_minutes = item.travel_after_minutes
                row.sort_order = item.sort_order
                row.name = location.name
                row.area_code = location.area_code
                row.time_zone = location.time_zone
                row.address_ciphertext = location.address_ciphertext
                row.crypto_key_version = location.crypto_key_version
                stamp(row, ctx.actor_id)
            result.append((row, location))
        for binding_id in sorted(changed_binding_ids):
            binding = next((item for item in old_rows if item.id == binding_id), None)
            if binding is None:
                continue
            location = ctx.db.get(ServiceLocation, binding.location_id)
            if location is None:
                continue
            suspend_invalid_future_bookings(
                ctx,
                location,
                "grant_location_changed",
                "权益地点的通勤缓冲已调整，原预约需要重新选择时间",
                changed_at,
                resources,
                grant_location_ids=[binding_id],
                force=True,
            )
        if unchanged:
            for binding in unchanged.values():
                location = ctx.db.get(ServiceLocation, binding.location_id)
                if location is None:
                    continue
                suspend_invalid_future_bookings(
                    ctx,
                    location,
                    "grant_location_removed",
                    "该权益已取消此服务地点，原预约需要重新选择地点和时间",
                    changed_at,
                    resources,
                    grant_location_ids=[binding.id],
                    force=True,
                )
            active_booking_locations = set(
                ctx.db.scalars(
                    select(YouthPartnerBooking.location_id)
                    .join(
                        BenefitServiceOrder,
                        BenefitServiceOrder.id == YouthPartnerBooking.service_order_id,
                    )
                    .where(
                        YouthPartnerBooking.location_id.in_([row.id for row in unchanged.values()]),
                        YouthPartnerBooking.is_del.is_(False),
                        BenefitServiceOrder.is_del.is_(False),
                        BenefitServiceOrder.status.in_(("reserved", "in_progress")),
                        or_(
                            BenefitServiceOrder.status == "in_progress",
                            BenefitServiceOrder.scheduled_start_at <= now_utc(),
                        ),
                    )
                )
            )
            if active_booking_locations:
                raise conflict(
                    "benefit_location_in_use",
                    "地点仍有进行中或待履约预约，不能从权益中移除",
                )
        for row in unchanged.values():
            row.is_del = True
            stamp(row, ctx.actor_id)
        ctx.db.flush()
        views = [
            {
                "grant_location_id": row.id,
                "service_location_id": location.id,
                "is_open": location.is_open,
                "name": location.name,
                "area_code": location.area_code,
                "time_zone": location.time_zone,
                **_private(keys, location),
                "travel_before_minutes": row.travel_before_minutes,
                "travel_after_minutes": row.travel_after_minutes,
                "sort_order": row.sort_order,
            }
            for row, location in result
        ]
        return sorted(views, key=lambda item: (item["sort_order"], item["service_location_id"]))
