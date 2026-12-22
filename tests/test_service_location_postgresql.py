"""Opt-in PostgreSQL acceptance using an isolated, disposable schema."""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.db.database import get_db
from app.main import app
from app.models import Base, BenefitBalance, BenefitGrant, BenefitIssueRequest, BenefitPurchaseBatch, BenefitServiceOrder, Enterprise, ServiceLocation, User
from app.services.service_location_lifecycle import reconcile_due_service_locations
from test_benefit_flows import OPS, USER, configure, configure_benefit_settings, send
from test_youth_partner_flows import all_day_hours, prepare
from test_youth_partner_flows import test_location_relocation_distinguishes_correction_and_preserves_booking_history as verify_relocation
from test_benefit_coordination import CASES, invalidated_booking


@pytest.fixture
def pg_benefits(monkeypatch, tmp_path):
    if os.environ.get("MARS_POSTGRES_ACCEPTANCE") != "1":
        pytest.skip("Set MARS_POSTGRES_ACCEPTANCE=1 to use an isolated PostgreSQL schema")
    settings = get_settings()
    control = create_engine(settings.database_url, connect_args=settings.database_connect_args)
    schema = f"mars_location_acceptance_{uuid4().hex}"
    engine = create_engine(
        settings.database_url,
        connect_args={
            **settings.database_connect_args,
            "options": f"-c timezone=UTC -c search_path={schema} -c lock_timeout=8000",
        },
        hide_parameters=True,
    )
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        configure_benefit_settings(monkeypatch, tmp_path)
        tables = {t for t in Base.metadata.tables.values() if t.name.startswith((
            "t_benefit_", "t_enterprise", "t_youth_partner_", "t_service_", "t_user_notification"
        ))}
        tables.update(Base.metadata.tables[name] for name in ("t_user", "t_auth_session", "t_media_asset"))
        pending = list(tables)
        while pending:
            for fk in pending.pop().foreign_keys:
                target = fk.column.table
                if target not in tables:
                    tables.add(target)
                    pending.append(target)
        with engine.begin() as conn:
            assert conn.scalar(text("SELECT current_schema()")) == schema
            conn.execute(text("CREATE SEQUENCE t_user_id_seq"))
            with monkeypatch.context() as patch:
                patch.setattr(User.__table__.c.id.server_default, "arg", text("nextval('t_user_id_seq')"))
                Base.metadata.create_all(conn, tables=list(tables))
            conn.execute(text("""INSERT INTO t_user(id, username, display_name, phone)
                VALUES (1,'alice','Alice','13800000001'), (2,'bob','Bob','13800000002'),
                       (3,'carol','Carol','13800000003')"""))
            conn.execute(text("SELECT setval('t_user_id_seq', 3)"))
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        def override_db():
            with factory() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
        with TestClient(app) as client:
            yield (client, tmp_path), engine
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_location_relocation_on_postgresql(pg_benefits):
    benefits, _ = pg_benefits
    verify_relocation(benefits)


def test_location_migration_and_concurrent_booking(pg_benefits):
    benefits, engine = pg_benefits
    client, admin, customer, partner, balance, location, path, partner_id, start = prepare(benefits)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    # Seeded ORM schema is the starting point; exercise real downgrade and upgrade DDL.
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.stamp(config, "20261222_02")
        command.downgrade(config, "20261213_01")
        assert not inspect(conn).has_table("t_service_location")
        before = conn.execute(text("SELECT id, grant_id, address_ciphertext FROM t_benefit_grant_service_location")).all()
        command.upgrade(config, "20261222_02")
        assert inspect(conn).get_pk_constraint("t_service_location")["constrained_columns"] == ["id"]
        assert conn.execute(text("SELECT id, grant_id, address_ciphertext FROM t_benefit_grant_service_location")).all() == before
        assert conn.scalar(text("SELECT count(*) FROM t_benefit_grant_service_location b JOIN t_service_location l ON b.location_id=l.id")) == len(before)
        assert conn.scalar(text("SELECT nextval(pg_get_serial_sequence('t_service_location','id'))")) > max(row.id for row in before)
        assert conn.scalar(text("SELECT count(*) FROM t_youth_partner_availability WHERE locations_explicit")) == 0

    # 首版地点迁移没有营业时间，新规则要求维护方显式登记时间。
    root = f"{USER}/benefit-balances/{balance}"
    slots_url = f"{root}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}"
    assert send(client, "GET", slots_url, customer)["slots"] == []
    owner_path = f"/api/enterprises/{path.split('/')[3]}/service-locations/{location['service_location_id']}"
    send(client, "PATCH", owner_path, admin, {"weekly_opening_hours": all_day_hours()})
    saved = send(client, "PUT", f"{USER}/youth-partner-availability?date={start.date()}", partner, {
        "windows": [{"starts_at": start.isoformat(), "ends_at": (start.replace(hour=15)).isoformat(),
                     "service_location_ids": [location["service_location_id"]]}],
    })
    assert saved["available_windows"][0]["service_location_ids"] == [location["service_location_id"]]
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM t_youth_partner_availability_location")) == 1

    # A different enterprise has no live rights and must close independently.
    with contextmanager(app.dependency_overrides[get_db])() as db:
        with db.begin():
            original = db.get(ServiceLocation, location["service_location_id"])
            other = Enterprise(code="no-rights", display_name="No rights")
            db.add(other)
            db.flush()
            other_location = ServiceLocation(
                source_type="enterprise", enterprise_id=other.id, service_type="benefit",
                name="Other location", area_code=original.area_code, time_zone=original.time_zone,
                address_ciphertext=original.address_ciphertext, crypto_key_version=original.crypto_key_version,
                weekly_opening_hours=all_day_hours(),
            )
            db.add(other_location)
            db.flush()
            other_id = other_location.id
        assert reconcile_due_service_locations(db) == 1
        assert not db.get(ServiceLocation, other_id).is_open
        assert db.get(ServiceLocation, location["service_location_id"]).is_open

    root = f"{USER}/benefit-balances/{balance}"
    slots = send(client, "GET", f"{root}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"]
    payload = {"partner_id": partner_id, "grant_location_id": location["grant_location_id"], "starts_at": slots[0]["starts_at"]}
    barrier = Barrier(2)

    def book():
        barrier.wait(timeout=10)
        return client.post(f"{root}/youth-partner-bookings", headers={**customer, "Idempotency-Key": str(uuid4())}, json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=45) for future in (pool.submit(book), pool.submit(book))]
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    order_id = next(r.json()["order_id"] for r in results if r.status_code == 201)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
    enterprise_id = int(path.split("/")[3])
    location_path = f"/api/enterprises/{enterprise_id}/service-locations/{location['service_location_id']}"
    barrier = Barrier(2)

    def close():
        barrier.wait(timeout=10)
        return client.patch(location_path, headers=admin, json={"is_open": False})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=45) for future in (pool.submit(close), pool.submit(close))]
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
        assert db.get(BenefitServiceOrder, order_id).status == "cancelled"
        assert len(list(db.scalars(select(BenefitServiceOrder)))) == 1
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 1
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 2
    # Exercise the real worker query as well as the location write path.
    with contextmanager(app.dependency_overrides[get_db])() as db:
        with db.begin():
            db.get(ServiceLocation, location["service_location_id"]).is_open = True
        assert reconcile_due_service_locations(db) == 1
        assert reconcile_due_service_locations(db) == 0
    send(client, "PATCH", location_path, admin, {"is_open": True})
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        booking_future, close_future = pool.submit(book), pool.submit(close)
        booking_reply = booking_future.result(timeout=45)
        close_reply = close_future.result(timeout=45)
    assert booking_reply.status_code in (201, 409), booking_reply.text
    assert close_reply.status_code in (200, 409), close_reply.text
    if close_reply.status_code == 409:
        assert close_reply.json()["code"] == "service_location_booking_changed"
        send(client, "PATCH", location_path, admin, {"is_open": False})
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
        assert not db.get(ServiceLocation, location["service_location_id"]).is_open
        assert all(row.status == "cancelled" for row in db.scalars(select(BenefitServiceOrder)))


def test_enterprise_location_limit_concurrent_old_and_new_paths(pg_benefits, monkeypatch):
    benefits, _ = pg_benefits
    client, admin, _, _, _, location, old_path, _, _ = prepare(benefits)
    monkeypatch.setattr(get_settings(), "benefit_enterprise_service_location_limit", 2)
    enterprise_id = int(old_path.split("/")[3])
    path = f"/api/enterprises/{enterprise_id}/service-locations"
    body = {"name": "New venue", "area_code": "A1", "time_zone": "Asia/Shanghai", "address": "Address",
            "weekly_opening_hours": all_day_hours()}
    legacy_body = {**body, "travel_before_minutes": 0, "travel_after_minutes": 0}
    barrier = Barrier(2)

    def create_master():
        barrier.wait(timeout=10)
        return client.post(path, headers=admin, json=body)

    def create_legacy():
        barrier.wait(timeout=10)
        return client.put(old_path, headers=admin, json={"items": [location, legacy_body]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create_master), pool.submit(create_legacy)]
        replies = [future.result(timeout=45) for future in futures]
    assert sum(response.status_code in (200, 201) for response in replies) == 1
    rejected = next(response for response in replies if response.status_code not in (200, 201))
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "enterprise_location_limit_exceeded"
    assert send(client, "GET", path, admin)["total"] == 2


def test_concurrent_location_duplicate_registration(pg_benefits):
    benefits, _ = pg_benefits
    client, admin, _, _, _, location, old_path, _, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    path = f"/api/enterprises/{enterprise_id}/service-locations"
    body = {"name": "Concurrent site", "area_code": "A1", "time_zone": "Asia/Shanghai",
            "address": "Same address", "weekly_opening_hours": all_day_hours()}
    old_body = {**body, "travel_before_minutes": 0, "travel_after_minutes": 0}
    barrier = Barrier(2)

    def create_master():
        barrier.wait(timeout=10)
        return client.post(path, headers=admin, json=body)

    def create_legacy():
        barrier.wait(timeout=10)
        return client.put(old_path, headers=admin, json={"items": [location, old_body]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create_master), pool.submit(create_legacy)]
        replies = [future.result(timeout=45) for future in futures]
    assert sum(reply.status_code in (200, 201) for reply in replies) == 1
    rejected = next(reply for reply in replies if reply.status_code not in (200, 201))
    assert rejected.status_code == 409 and rejected.json()["code"] == "service_location_duplicate"
    assert send(client, "GET", path, admin)["total"] == 2

    barrier = Barrier(2)

    def create_operator():
        barrier.wait(timeout=10)
        return client.post(f"{OPS}/service-locations", headers=admin, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create_operator) for _ in range(2)]
        replies = [future.result(timeout=45) for future in futures]
    assert sorted(reply.status_code for reply in replies) == [201, 409]
    assert next(reply for reply in replies if reply.status_code == 409).json()["code"] == "service_location_duplicate"
    assert send(client, "GET", f"{OPS}/service-locations", admin)["total"] == 1


def test_concurrent_cross_location_bookings_respect_travel_gap(pg_benefits, monkeypatch):
    monkeypatch.setattr(get_settings(), "benefit_youth_partner_cross_location_travel_minutes", 30)
    benefits, _ = pg_benefits
    client, admin, customer, partner, balance, location, path, partner_id, start = prepare(benefits)
    enterprise_id, grant_id = map(int, path.split("/")[3:6:2])
    first_input = {**location, "travel_before_minutes": 0, "travel_after_minutes": 0}
    second_input = {key: value for key, value in first_input.items() if key != "location_id"}
    second_input["weekly_opening_hours"] = all_day_hours()
    first, second = send(client, "PUT", path, admin, {"items": [first_input, {**second_input, "name": "Second venue"}]})
    with contextmanager(app.dependency_overrides[get_db])() as db:
        batch_id = db.get(BenefitIssueRequest, db.get(BenefitGrant, grant_id).issue_request_id).purchase_batch_id
    other_grant = send(client, "POST", f"/api/enterprises/{enterprise_id}/benefit-purchases/{batch_id}/issues", admin,
        {"items": [{"recipient_phone": "13800000001"}]}, 201, uuid4())["items"][0]["grant_id"]
    other_location = send(client, "PUT", f"/api/enterprises/{enterprise_id}/benefit-grants/{other_grant}/service-locations/bindings", admin,
        {"items": [{"service_location_id": second["service_location_id"]}]})[0]
    other_balance = send(client, "POST", f"{USER}/benefit-claims", admin, {"grant_id": other_grant}, 201)["cards"][0]["balance_id"]
    day = start.date().isoformat()
    send(client, "PUT", f"{USER}/youth-partner-calendar/{day}", partner, {
        "version": 0, "windows": [{"start_local": "09:00", "end_local": "14:00",
            "service_location_ids": [first["service_location_id"], second["service_location_id"]]}],
        "booking_start_times": ["10:00", "11:05", "11:15"],
    })
    barrier = Barrier(2)

    def book(actor, balance_id, place, starts_at):
        barrier.wait(timeout=10)
        return client.post(f"{USER}/benefit-balances/{balance_id}/youth-partner-bookings",
            headers={**actor, "Idempotency-Key": str(uuid4())}, json={"partner_id": partner_id,
                "grant_location_id": place["grant_location_id"], "starts_at": f"{day}T{starts_at}:00+08:00"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(book, customer, balance, first, "10:00"),
                   pool.submit(book, admin, other_balance, other_location, "11:05")]
        results = [future.result(timeout=45) for future in futures]
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    rejected = next(r for r in results if r.status_code == 409)
    assert rejected.json()["code"] == "appointment_slot_unavailable"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count + db.get(BenefitBalance, other_balance).reserved_count == 1


def test_concurrent_binding_removal_and_schedule_closure_release_once(pg_benefits):
    benefits, _ = pg_benefits
    client, admin, customer, partner, balance, location, path, partner_id, start = prepare(benefits)
    day = start.date().isoformat()
    day_path = f"{USER}/youth-partner-calendar/{day}"
    send(client, "PUT", day_path, partner, {
        "version": 0, "windows": [{"start_local": "09:00", "end_local": "14:00",
            "service_location_ids": [location["service_location_id"]]}],
        "booking_start_times": ["10:00"],
    })
    booking = send(client, "POST", f"{USER}/benefit-balances/{balance}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"],
        "starts_at": f"{day}T10:00:00+08:00",
    }, 201, uuid4())
    barrier = Barrier(2)

    def unbind():
        barrier.wait(timeout=10)
        return client.put(f"{path}/bindings", headers=admin, json={"items": []})

    def close_schedule():
        barrier.wait(timeout=10)
        return client.put(day_path, headers=partner, json={
            "version": 1, "windows": [], "booking_start_times": [],
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(unbind), pool.submit(close_schedule)]
        results = [future.result(timeout=45) for future in futures]
    assert [reply.status_code for reply in results] == [200, 200], [reply.text for reply in results]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
        assert db.get(BenefitServiceOrder, booking["order_id"]).status == "cancelled"
    assert send(client, "GET", f"{USER}/notifications", customer)["total"] == 1
    assert send(client, "GET", f"{USER}/notifications", partner)["total"] == 2


def test_purchase_grant_lock_order_under_concurrent_writes(pg_benefits):
    from datetime import timedelta
    from app.workers.benefits import expire_benefit_records

    benefits, engine = pg_benefits
    client, admin, customer, _, enterprise_id, batch_id, _, now = configure(
        benefits, units=4, youth=True
    )
    enterprise = f"/api/enterprises/{enterprise_id}"
    issue_path = f"{enterprise}/benefit-purchases/{batch_id}/issues"
    issue_body = {"items": [{"recipient_phone": "13800000002"}]}
    location_body = {"name": "Venue", "area_code": "A1", "time_zone": "Asia/Shanghai", "address": "Address",
                     "weekly_opening_hours": all_day_hours()}
    location = send(client, "POST", f"{enterprise}/service-locations", admin, location_body, 201)
    sequences = []
    active = {}
    lock_tables = re.compile(r"\bFROM (t_enterprise|t_benefit_purchase_batch|t_benefit_grant)\s")

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" in statement:
            table = lock_tables.search(statement)
            if table:
                active.setdefault(id(conn), []).append(table.group(1))

    def finish(conn):
        sequence = active.pop(id(conn), [])
        if sequence:
            sequences.append(sequence)

    def race(first, second):
        barrier = Barrier(2)

        def run(operation):
            barrier.wait(timeout=10)
            return operation()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run, first), pool.submit(run, second)]
            return [future.result(timeout=45) for future in futures]

    def issue():
        return client.post(issue_path, headers={**admin, "Idempotency-Key": str(uuid4())}, json=issue_body)

    def new_grant():
        reply = issue()
        assert reply.status_code == 201, reply.text
        return reply.json()["items"][0]["grant_id"]

    def void(grant_id):
        return client.post(f"{enterprise}/benefit-grants/{grant_id}/void", headers=admin, json={"reason": "Test void"})

    event.listen(engine, "before_cursor_execute", capture)
    event.listen(engine, "commit", finish)
    event.listen(engine, "rollback", finish)
    try:
        # 新旧绑定入口分别与作废竞争，最终都只能留下合法的终态。
        for legacy in (False, True):
            grant_id = new_grant()
            path = f"{enterprise}/benefit-grants/{grant_id}/service-locations"
            body = {"items": [{"service_location_id": location["location_id"]}]}
            if legacy:
                body = {"items": [{**location_body, "name": "Legacy venue",
                                   "travel_before_minutes": 0, "travel_after_minutes": 0}]}
            else:
                path += "/bindings"
            bound, voided = race(
                lambda: client.put(path, headers=admin, json=body), lambda: void(grant_id)
            )
            assert bound.status_code in (200, 409), bound.text
            assert voided.status_code == 200, voided.text
            if bound.status_code == 409:
                assert bound.json()["code"] == "benefit_location_unavailable"
            with contextmanager(app.dependency_overrides[get_db])() as db:
                assert db.get(BenefitGrant, grant_id).status == "voided"

        grant_id = new_grant()
        claimed, voided = race(
            lambda: client.post(f"{USER}/benefit-claims", headers=customer, json={"grant_id": grant_id}),
            lambda: void(grant_id),
        )
        assert (claimed.status_code, voided.status_code) in ((201, 409), (409, 200))

        expired_id = new_grant()
        with contextmanager(app.dependency_overrides[get_db])() as db, db.begin():
            db.get(BenefitGrant, expired_id).claim_expires_at = now - timedelta(seconds=1)

        def expire():
            with contextmanager(app.dependency_overrides[get_db])() as db:
                return expire_benefit_records(db)

        expiry_path = f"{enterprise}/benefit-grants/{expired_id}/service-locations/bindings"
        bound, expired = race(
            lambda: client.put(expiry_path, headers=admin,
                               json={"items": [{"service_location_id": location["location_id"]}]}),
            expire,
        )
        assert bound.status_code in (200, 409), bound.text
        assert expired[0] == 1
        with contextmanager(app.dependency_overrides[get_db])() as db:
            assert db.get(BenefitGrant, expired_id).status == "expired"

        # 草稿激活与发放竞争，发放关闭也与发放竞争。
        with contextmanager(app.dependency_overrides[get_db])() as db:
            batch = db.get(BenefitPurchaseBatch, batch_id)
            draft_body = {
                "enterprise_id": enterprise_id, "package_id": batch.package_id,
                "purchase_reference": "SALE-02", "purchased_units": 2, "paid_amount_minor": 2500,
                "issue_until": batch.issue_until.isoformat(), "claim_until": batch.claim_until.isoformat(),
                "service_valid_from": batch.service_valid_from.isoformat(),
                "service_valid_until": batch.service_valid_until.isoformat(),
            }
        draft_id = send(client, "POST", f"{OPS}/benefit-purchases", admin, draft_body, 201)["purchase_batch_id"]
        activated, issued = race(
            lambda: client.post(f"{OPS}/benefit-purchases/{draft_id}/activate", headers=admin,
                                json={"paid_at": now.isoformat()}),
            lambda: client.post(f"{enterprise}/benefit-purchases/{draft_id}/issues",
                                headers={**admin, "Idempotency-Key": str(uuid4())}, json=issue_body),
        )
        assert activated.status_code == 200, activated.text
        assert issued.status_code in (201, 409), issued.text
        closed, issued = race(
            lambda: client.post(f"{OPS}/benefit-purchases/{batch_id}/close", headers=admin),
            issue,
        )
        assert closed.status_code == 200, closed.text
        assert issued.status_code in (201, 409), issued.text
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        event.remove(engine, "commit", finish)
        event.remove(engine, "rollback", finish)

    # 验证真实 PostgreSQL 收到的 SQL 顺序，避免仅靠竞争时机碰巧通过。
    grant_sequences = [seq for seq in sequences if "t_benefit_grant" in seq]
    assert len(grant_sequences) >= 5
    for seq in sequences:
        if "t_benefit_purchase_batch" in seq:
            assert seq.index("t_enterprise") < seq.index("t_benefit_purchase_batch"), seq
        if "t_benefit_grant" in seq:
            assert seq.index("t_benefit_purchase_batch") < seq.index("t_benefit_grant"), seq


def test_coordination_backfill_and_concurrent_claim(pg_benefits, monkeypatch):
    from app.models import BenefitCoordinationCase, UserNotification
    from app.services import notification_push

    benefits, engine = pg_benefits
    settings = get_settings()
    monkeypatch.setattr(settings, "notification_push_provider", "disabled")
    client, admin, customer, partner, balance, _, _, order_id = invalidated_booking(benefits)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.stamp(config, "20261222_02")
        command.downgrade(config, "20261221_02")
        command.upgrade(config, "20261222_02")
    case = send(client, "GET", CASES, admin)["items"][0]
    assert case["service_order_id"] == order_id
    assert send(client, "GET", f"{USER}/notifications", customer)["items"][0]["payload"]["coordination_case_id"] == case["case_id"]
    path = f"{CASES}/{case['case_id']}/actions"
    barrier = Barrier(2)
    monkeypatch.setattr(settings, "notification_push_provider", "mock")

    def claim():
        barrier.wait(timeout=10)
        return client.post(path, headers=admin, json={"action": "claim", "expected_version": 1})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=45) for future in (pool.submit(claim), pool.submit(claim))]
    assert sorted(reply.status_code for reply in results) == [200, 409], [reply.text for reply in results]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitCoordinationCase, case["case_id"]).version == 2
        assert db.get(BenefitBalance, balance).reserved_count == 0
    barrier = Barrier(2)

    def dispatch():
        with contextmanager(app.dependency_overrides[get_db])() as db:
            barrier.wait(timeout=10)
            return notification_push.dispatch_notifications(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=45) for future in (pool.submit(dispatch), pool.submit(dispatch))]
    assert sum(results) == 1
    with contextmanager(app.dependency_overrides[get_db])() as db:
        pushed = db.scalars(select(UserNotification).where(UserNotification.push_status == "accepted")).all()
        assert len(pushed) == 1 and pushed[0].push_attempt_count == 1


def test_concurrent_rebooking_by_request_and_historical_order(pg_benefits):
    benefits, _ = pg_benefits
    client, admin, customer, _, balance, master, booking, original_id = invalidated_booking(benefits)
    original = send(client, "GET", f"{USER}/benefit-service-orders/{original_id}", customer)
    request_id = original["booking_request_id"]
    send(client, "PATCH", master, admin, {"is_open": True})
    base = f"{USER}/benefit-balances/{balance}"
    slots = send(client, "GET", f"{base}/youth-partners/{booking['partner_id']}/slots?grant_location_id={booking['grant_location_id']}", customer)["slots"]
    barrier = Barrier(2)

    def rebook(body):
        barrier.wait(timeout=10)
        return client.post(f"{base}/youth-partner-bookings",
                           headers={**customer, "Idempotency-Key": str(uuid4())}, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(rebook, {**booking, "booking_request_id": request_id}),
            pool.submit(rebook, {**booking, "starts_at": slots[-1]["starts_at"],
                                 "reschedule_of_order_id": original_id}),
        ]
        replies = [future.result(timeout=45) for future in futures]
    assert sorted(reply.status_code for reply in replies) == [201, 409], [reply.text for reply in replies]
    request = send(client, "GET", f"{USER}/benefit-booking-requests/{request_id}", customer)
    assert len(request["attempts"]) == 2 and request["status"] == "pending_confirmation"
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 1
    send(client, "PATCH", master, admin, {"is_open": False})
    assert send(client, "GET", CASES, admin)["total"] == 1


def test_concurrent_booking_expiry_notifications(pg_benefits, monkeypatch):
    from datetime import datetime
    from app.services import youth_partner_bookings

    benefits, _ = pg_benefits
    client, admin, customer, partner, balance, location, _, partner_id, _ = prepare(benefits)
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"],
        "starts_at": slot["starts_at"],
    }, 201, uuid4())
    expired_at = datetime.fromisoformat(order["confirm_by"].replace("Z", "+00:00"))
    monkeypatch.setattr(youth_partner_bookings, "now_utc", lambda: expired_at)
    barrier = Barrier(2)

    def expire():
        with contextmanager(app.dependency_overrides[get_db])() as db:
            barrier.wait(timeout=10)
            return youth_partner_bookings.expire_bookings(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(expire) for _ in range(2)]
        assert sorted(future.result(timeout=45) for future in futures) == [0, 1]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        assert db.get(BenefitBalance, balance).reserved_count == 0
    for actor in (customer, partner):
        notices = send(client, "GET", f"{USER}/notifications", actor)["items"]
        expired = [notice for notice in notices if notice["type"] == "service_booking_confirmation_expired"]
        assert len(expired) == 1
        assert expired[0]["payload"]["booking_request_id"] == order["booking_request_id"]
    assert send(client, "GET", f"{USER}/notifications", admin)["total"] == 0


def test_platform_supervision_serializes_with_enterprise_enable(pg_benefits):
    benefits, _ = pg_benefits
    client, admin, customer, partner, balance, location, old_path, partner_id, _ = prepare(benefits)
    enterprise_id = int(old_path.split("/")[3])
    location_id = location["service_location_id"]
    owner_path = f"/api/enterprises/{enterprise_id}/service-locations/{location_id}"
    supervision = f"{OPS}/enterprise-service-locations/{location_id}/supervision"
    base = f"{USER}/benefit-balances/{balance}"
    slot = send(client, "GET", f"{base}/youth-partners/{partner_id}/slots?grant_location_id={location['grant_location_id']}", customer)["slots"][0]
    order = send(client, "POST", f"{base}/youth-partner-bookings", customer, {
        "partner_id": partner_id, "grant_location_id": location["grant_location_id"],
        "starts_at": slot["starts_at"],
    }, 201, uuid4())
    barrier = Barrier(2)

    def pause():
        barrier.wait(timeout=10)
        return client.patch(supervision, headers=admin, json={"platform_enabled": False, "reason": "整改"})

    def enable():
        barrier.wait(timeout=10)
        return client.patch(owner_path, headers=admin, json={"is_open": True})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(pause), pool.submit(enable)]
        replies = [future.result(timeout=45) for future in futures]
    assert [reply.status_code for reply in replies] == [200, 200], [reply.text for reply in replies]
    with contextmanager(app.dependency_overrides[get_db])() as db:
        row = db.get(ServiceLocation, location_id)
        assert not row.is_open and not row.platform_enabled and row.owner_enabled
        assert db.get(BenefitBalance, balance).reserved_count == 0
        assert db.get(BenefitServiceOrder, order["order_id"]).terminal_reason == "location_platform_suspended"
        db.rollback()
        assert reconcile_due_service_locations(db) == 0
    assert send(client, "GET", CASES, admin)["total"] == 1
    for actor in (customer, partner):
        notices = send(client, "GET", f"{USER}/notifications", actor)["items"]
        assert sum(item["type"] == "service_reschedule_required" for item in notices) == 1
