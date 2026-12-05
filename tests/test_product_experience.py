"""[新增] 使用隔离数据库验证产品体验的完整调用链。"""

from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import JSON, Integer, select, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from app.core.config import get_settings
from app.db.database import get_db
from app.main import app
from app.models import (
    Base,
    BenefitBalance,
    BenefitOrderEvent,
    MediaAsset,
    ProductExperiencePreview,
    ProductExperienceRound,
)
from app.services import aliyun_try_on, product_experience_worker
from app.services.benefit_common import BenefitError
from app.services.benefit_common import now_utc
from app.services.object_storage_service import ObjectStorageService
from app.services.product_media import OUTPUT_TYPE, decode_image, encode_jpeg
from test_benefit_flows import OPS, USER, benefits, configure, send
from test_user_relationships import RELATIONSHIPS, client, confirm_relationship

EXPERIENCES = "/api/product-experiences"


@pytest.fixture
def product_setup(benefits, monkeypatch):
    monkeypatch.setattr(get_settings(), "product_experience_provider", "mock")
    with _database() as db:
        engine = db.get_bind()
    tables = [table for table in Base.metadata.sorted_tables if table.name.startswith("t_product")]
    for table in tables:
        pk = table.c.id
        monkeypatch.setattr(pk, "type", pk.type.with_variant(Integer(), "sqlite"))
        for col in table.c:
            if isinstance(col.type, (ARRAY, JSONB)):
                default = "'[]'" if isinstance(col.type, ARRAY) else "'{}'"
                monkeypatch.setattr(col, "type", col.type.with_variant(JSON(), "sqlite"))
                monkeypatch.setattr(col.server_default, "arg", text(default))
        for check in table.constraints:
            sqlite_rules = {
                "ck_product_version_modes": "status = 'draft' OR json_array_length(generation_modes) > 0",
                "ck_product_preview_fingerprint": "request_fingerprint REGEXP '^[a-f0-9]{64}$'",
            }
            if check.name in sqlite_rules:
                monkeypatch.setattr(check, "sqltext", text(sqlite_rules[check.name]))
        for index in table.indexes:
            predicate = index.dialect_options["postgresql"]["where"]
            if predicate is not None:
                monkeypatch.setitem(index.dialect_options["sqlite"], "where", predicate)
    with engine.begin() as conn:
        Base.metadata.create_all(conn, tables=tables)
    return benefits


def _database():
    return contextmanager(app.dependency_overrides[get_db])()


def _upload(
    client, headers, auth_path, complete_prefix, data, *, round_id=None, content_type="image/png"
):
    filename = "example.jpg" if content_type == "image/jpeg" else "example.png"
    body = {"filename": filename, "content_type": content_type, "size_bytes": len(data)}
    key = "asset_id"
    if round_id is not None:
        body["round_id"] = round_id
        key = "photo_id"
    auth = send(client, "POST", auth_path, headers, body, expected=201)
    response = client.put(auth["upload_url"], headers=auth["required_headers"], content=data)
    assert response.status_code == 200, response.text
    path = f"{complete_prefix}/{auth[key]}/complete"
    confirmed = send(client, "POST", path, headers)
    assert confirmed[key] == send(client, "POST", path, headers)[key]
    return confirmed[key]


def _png(color, size):
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _catalog(client, admin, *, reference_size=(80, 90)):
    category = send(
        client,
        "POST",
        f"{OPS}/product-categories",
        admin,
        {"code": "clothing", "name": "服装"},
        expected=201,
    )["id"]
    send(client, "PATCH", f"{OPS}/product-categories/{category}", admin, {"sort_order": 3})
    product = send(client, "POST", f"{OPS}/products", admin, {"code": "red-shirt"}, expected=201)[
        "id"
    ]
    image = _upload(
        client,
        admin,
        f"{OPS}/product-images/upload-authorizations",
        f"{OPS}/product-images",
        _png("red", reference_size),
    )
    versions = f"{OPS}/products/{product}/versions"
    draft = {
        "category_id": category,
        "name": "红衬衫",
        "generation_modes": ["try_on", "scene_composite"],
        "images": [{"media_asset_id": image, "is_cover": True}],
    }
    row = send(client, "POST", versions, admin, draft, expected=201)
    version = row["product_version_id"]
    send(client, "PUT", f"{versions}/{version}", admin, draft)
    send(client, "POST", f"{versions}/{version}/publish", admin)
    assert send(client, "GET", versions, admin)["total"] == 1
    assert (
        send(client, "GET", f"{OPS}/products", admin)["items"][0]["current_version"][
            "product_version_id"
        ]
        == version
    )
    return product, version, draft, versions


def _round_setup(benefits, *, reference_size=(80, 90)):
    client, admin, owner, friend, enterprise, batch, _, _ = configure(benefits, 1, online=True)
    path = f"/api/enterprises/{enterprise}/benefit-purchases/{batch}/issues"
    issued = send(
        client,
        "POST",
        path,
        admin,
        {"items": [{"recipient_phone": "13800000002"}]},
        expected=201,
        key=uuid4(),
    )
    grant = send(
        client,
        "POST",
        f"{USER}/benefit-claims",
        owner,
        {"grant_id": issued["items"][0]["grant_id"]},
        expected=201,
    )
    assert grant["cards"][0]["online_handler"] == "product_experience"
    balance = grant["cards"][0]["balance_id"]
    opening = f"{USER}/benefit-balances/{balance}/product-experience-rounds"
    row = send(client, "POST", opening, owner, expected=201)
    assert row == send(client, "POST", opening, owner)
    assert row["preview_remaining"] == 20
    photo = _upload(
        client,
        owner,
        f"{EXPERIENCES}/photo-upload-authorizations",
        f"{EXPERIENCES}/photos",
        _png("green", (720, 960)),
        round_id=row["round_id"],
    )
    product, version, draft, versions = _catalog(client, admin, reference_size=reference_size)
    return (
        client,
        admin,
        owner,
        friend,
        row,
        balance,
        photo,
        product,
        version,
        draft,
        versions,
        opening,
    )


def _run_worker():
    with _database() as db:
        assert product_experience_worker.run_next_preview(
            db, ObjectStorageService("http://testserver")
        )


def test_aliyun_try_on_worker_sends_signed_urls_and_persists_one_generation(product_setup, monkeypatch):
    """[新增] 使用真实签名逻辑与模拟 SDK 验证提交、成图、失败和权益计数。"""
    client, _, owner, _, row, balance, photo, product, version, *_ = _round_setup(
        product_setup, reference_size=(320, 360)
    )
    route = f"{EXPERIENCES}/rounds/{row['round_id']}"
    payload = {
        "photo_id": photo,
        "product_id": product,
        "product_version_id": version,
        "mode": "try_on",
    }
    settings = get_settings()
    mock_storage = ObjectStorageService("http://testserver", settings=settings.model_copy())
    result_url = "https://example.oss-cn-beijing.aliyuncs.com/result.png?signature=demo"
    preset = _png("purple", (768, 1024))
    calls = []

    class Client:
        def __init__(self, config):
            assert config.endpoint == "aidge.cn-beijing.aliyuncs.com"
            assert config.access_key_id == "aidge-test"
            assert config.retry_options.retryable is False

        def ai_try_on(self, request):
            calls.append(request.to_map())
            return SimpleNamespace(
                body=SimpleNamespace(
                    success=len(calls) == 1,
                    data=SimpleNamespace(image_url=result_url),
                    request_id="provider-request-123",
                )
            )

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == result_url and timeout == 30
            return BytesIO(preset)

    monkeypatch.setattr(aliyun_try_on, "Client", Client)
    monkeypatch.setattr(aliyun_try_on, "build_opener", lambda *args: Opener())
    with monkeypatch.context() as cloud:
        cloud.setattr(settings, "product_experience_provider", "aliyun_aidge")
        send(client, "POST", f"{route}/previews", owner, payload, expected=503, key=uuid4())
        for field, value in {
            "object_storage_mode": "s3",
            "object_storage_bucket": "mars",
            "object_storage_endpoint_url": "https://oss.example.com",
            "object_storage_access_key_id": "storage-test",
            "object_storage_secret_access_key": SecretStr("storage-only"),
            "product_experience_aliyun_access_key_id": "aidge-test",
            "product_experience_aliyun_access_key_secret": SecretStr("aidge-only"),
        }.items():
            cloud.setattr(settings, field, value)
        actual_signer = ObjectStorageService("http://testserver")
        cloud.setattr(mock_storage, "for_asset", actual_signer.for_asset)
        send(
            client, "POST", f"{route}/previews", owner,
            {**payload, "mode": "scene_composite"}, expected=409, key=uuid4(),
        )
        key = uuid4()
        first = send(client, "POST", f"{route}/previews", owner, payload, expected=202, key=key)
        assert send(client, "POST", f"{route}/previews", owner, payload, key=key) == first
        second = send(client, "POST", f"{route}/previews", owner, payload, expected=202, key=uuid4())
        with _database() as db:
            assert product_experience_worker.run_next_preview(db, mock_storage)
            assert product_experience_worker.run_next_preview(db, mock_storage)
            assert not product_experience_worker.run_next_preview(db, mock_storage)

    assert len(calls) == 2
    for request in calls:
        assert set(request) == {"ModelImageUrl", "ClothImageUrl", "Resolution"}
        assert request["Resolution"] == "1K"
        assert request["ModelImageUrl"] != request["ClothImageUrl"]
        for field in ("ModelImageUrl", "ClothImageUrl"):
            parts = urlsplit(request[field])
            assert parts.scheme == "https" and parts.hostname == "oss.example.com"
            assert "X-Amz-Signature=" in parts.query
    ready = send(client, "GET", f"{route}/previews/{first['preview_id']}", owner)
    assert (ready["status"], ready["width_px"], ready["height_px"]) == ("succeeded", 540, 720)
    failed = send(client, "GET", f"{route}/previews/{second['preview_id']}", owner)
    assert (failed["status"], failed["preview_remaining"]) == ("failed", 19)
    with _database() as db:
        job = db.get(ProductExperiencePreview, first["preview_id"])
        assert job.model_code == aliyun_try_on.MODEL and job.provider_job_id == "provider-request-123"
        output = db.get(MediaAsset, job.output_asset_id)
        assert (output.width_px, output.height_px) == (768, 1024)
        assert db.get(BenefitBalance, balance).used_count == 0
    send(
        client, "POST", f"{route}/confirm", owner, {"preview_id": first["preview_id"]},
        expected=201, key=uuid4(),
    )
    with _database() as db:
        assert db.get(BenefitBalance, balance).used_count == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://example.oss-cn-beijing.aliyuncs.com/result.png",
        "https://aliyuncs.com.example.test/result.png",
        "https://127.0.0.1/result.png",
    ],
)
def test_aliyun_try_on_rejects_unapproved_result_urls(monkeypatch, url):
    """[新增] 供应商结果只接受配置范围内的 HTTPS 地址。"""
    def unexpected_request(*_args):
        pytest.fail("unexpected outbound request")

    monkeypatch.setattr(aliyun_try_on, "build_opener", unexpected_request)
    with pytest.raises(HTTPException) as error:
        aliyun_try_on._download_result(url, "aliyuncs.com")
    assert error.value.status_code == 502


def test_online_purchase_preview_confirm_and_share_product_experience(product_setup):
    (
        client,
        admin,
        owner,
        friend,
        row,
        balance,
        photo,
        product,
        version,
        draft,
        versions,
        opening,
    ) = _round_setup(product_setup)
    route = f"{EXPERIENCES}/rounds/{row['round_id']}"
    assert send(client, "GET", "/api/products/categories", owner)["items"][0]["sort_order"] == 3
    assert send(client, "GET", "/api/products?keyword=红", owner)["total"] == 1
    assert send(client, "GET", f"/api/products/{product}", owner)["cover"]["width_px"] == 80
    send(client, "GET", f"{OPS}/products", owner, expected=403)
    send(client, "GET", f"/api/media-assets/{photo}", owner, expected=404)
    assert send(client, "GET", "/api/media-assets", owner)["items"] == []
    payload = {
        "photo_id": photo,
        "product_id": product,
        "product_version_id": version,
        "mode": "try_on",
    }
    key = uuid4()
    pending = send(client, "POST", f"{route}/previews", owner, payload, expected=202, key=key)
    assert pending["preview_remaining"] == 19
    assert send(client, "POST", f"{route}/previews", owner, payload, key=key) == pending
    assert (
        send(
            client,
            "POST",
            f"{route}/previews",
            owner,
            {**payload, "mode": "scene_composite"},
            expected=409,
            key=key,
        )["code"]
        == "idempotency_conflict"
    )
    send(client, "DELETE", f"{EXPERIENCES}/photos/{photo}", owner, expected=409)
    assert (
        send(
            client,
            "POST",
            f"{route}/confirm",
            owner,
            {"preview_id": pending["preview_id"]},
            expected=409,
            key=uuid4(),
        )["code"]
        == "preview_not_ready"
    )
    send(client, "GET", route, friend, expected=404)
    revised = send(client, "POST", versions, admin, {**draft, "name": "第二版"}, expected=201)
    new_version = revised["product_version_id"]
    send(client, "POST", f"{versions}/{new_version}/publish", admin)
    assert (
        send(client, "POST", f"{route}/previews", owner, payload, expected=409, key=uuid4())["code"]
        == "product_version_changed"
    )
    _run_worker()
    complete = send(client, "GET", f"{route}/previews/{pending['preview_id']}", owner)
    assert (complete["status"], complete["width_px"], complete["height_px"]) == (
        "succeeded",
        540,
        720,
    )
    assert client.get(complete["preview_url"]).status_code == 200
    assert send(client, "GET", route, owner)["previews"][0]["preview_id"] == pending["preview_id"]
    with _database() as db:
        assert db.get(BenefitBalance, balance).used_count == 0
    body = {"preview_id": pending["preview_id"]}
    idem = uuid4()
    receipt = send(client, "POST", f"{route}/confirm", owner, body, expected=201, key=idem)
    assert send(client, "POST", f"{route}/confirm", owner, body, key=idem) == receipt
    assert send(client, "POST", f"{route}/confirm", owner, body, key=uuid4()) == receipt
    assert receipt["remaining_benefit_count"] == 0
    assert send(client, "POST", opening, owner, expected=409)["code"] == "benefit_quota_exhausted"
    with _database() as db:
        events = db.scalars(
            select(BenefitOrderEvent).order_by(BenefitOrderEvent.order_version)
        ).all()
        assert [(event.action, event.reserved_delta, event.used_delta) for event in events] == [
            ("create", 1, 0),
            ("start", 0, 0),
            ("complete", -1, 1),
        ]
    result = f"{EXPERIENCES}/results/{receipt['result_id']}"
    saved = send(client, "GET", result, owner)
    assert saved["product_version_id"] == version
    assert saved["image"]["width_px"] == 720
    assert send(client, "GET", f"{EXPERIENCES}/results", owner)["total"] == 1
    send(client, "GET", result, friend, expected=404)
    target = {"recipient_user_id": 3}
    send(client, "POST", f"{result}/shares", owner, target, expected=404, key=uuid4())
    relationship = confirm_relationship(
        client, owner, friend, user_id=3, kind="contact", code="contact_of"
    )
    share_key = uuid4()
    sent = send(client, "POST", f"{result}/shares", owner, target, expected=201, key=share_key)
    assert send(client, "POST", f"{result}/shares", owner, target, key=share_key) == sent
    direct = f"{EXPERIENCES}/shares/{sent['share_id']}"
    detail = send(client, "GET", direct, friend)
    assert detail["image"]["width_px"] == 720
    assert "source_asset_id" not in detail
    assert send(client, "GET", f"{EXPERIENCES}/shares?direction=incoming", friend)["total"] == 1
    send(client, "POST", f"{RELATIONSHIPS}/{relationship}/revoke", owner)
    send(client, "GET", direct, friend, expected=404)
    assert send(client, "GET", f"{EXPERIENCES}/shares?direction=incoming", friend)["total"] == 0
    confirm_relationship(client, owner, friend, user_id=3, kind="contact", code="contact_of")
    send(client, "GET", direct, friend, expected=404)
    # [新增] 同一幂等键仍回放旧分享，恢复好友关系后旧记录仍不可用。
    replayed = send(client, "POST", f"{result}/shares", owner, target, key=share_key)
    assert replayed["share_id"] == sent["share_id"] and replayed["status"] == "unavailable"
    again = send(client, "POST", f"{result}/shares", owner, target, expected=201, key=uuid4())
    new_share = f"{EXPERIENCES}/shares/{again['share_id']}"
    assert client.delete(new_share, headers=owner).status_code == 204
    send(client, "GET", new_share, friend, expected=404)
    assert client.delete(result, headers=owner).status_code == 204
    send(client, "GET", result, owner, expected=404)
    with _database() as db:
        assert db.get(BenefitBalance, balance).used_count == 1


@pytest.mark.parametrize(
    ("name", "category", "reference_name", "result_name"),
    [
        ("黑白条纹针织", "精选上装", "striped-knit", "result"),
        ("燕麦灰连帽卫衣", "潮流外套", "oat-hoodie", "oat-hoodie-result"),
        ("薄荷绿轻薄开衫", "潮流外套", "mint-cardigan", "mint-cardigan-result"),
        ("浅蓝阔腿牛仔裤", "下装裤裙", "wide-jeans", "wide-jeans-result"),
        ("米白百褶短裙", "下装裤裙", "pleated-skirt", "pleated-skirt-result"),
    ],
)
def test_mock_demo_images_use_the_normal_preview_and_confirmation_flow(
    product_setup, monkeypatch, name, category, reference_name, result_name
):
    client, admin, owner, _, row, balance, _, product, _, draft, versions, _ = _round_setup(
        product_setup
    )
    path = f"{EXPERIENCES}/mock-demo"
    response = client.get(path)
    assert response.status_code == 200
    demo = response.json()
    assert len(demo["products"]) == 5
    assert {item["category"] for item in demo["products"]} == {"精选上装", "潮流外套", "下装裤裙"}
    for field in ("product_name", "product_image_url", "result_image_url"):
        assert demo[field] == demo["products"][0][field]
    item = next(item for item in demo["products"] if item["product_name"] == name)
    assert item["category"] == category
    assert urlsplit(item["product_image_url"]).path == f"{path}/{reference_name}"
    assert urlsplit(item["result_image_url"]).path == f"{path}/{result_name}"

    def image(url):
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["content-type"] == OUTPUT_TYPE
        return response.content

    original = image(demo["person_image_url"])
    reference = image(item["product_image_url"])
    result = image(item["result_image_url"])
    assert original != result
    with _database() as db:
        assert db.get(BenefitBalance, balance).used_count == 0

    asset_id = _upload(
        client,
        admin,
        f"{OPS}/product-images/upload-authorizations",
        f"{OPS}/product-images",
        reference,
        content_type=OUTPUT_TYPE,
    )
    version = send(
        client,
        "POST",
        versions,
        admin,
        {**draft, "images": [{"media_asset_id": asset_id, "is_cover": True}]},
        expected=201,
    )["product_version_id"]
    send(client, "POST", f"{versions}/{version}/publish", admin)
    photo = _upload(
        client,
        owner,
        f"{EXPERIENCES}/photo-upload-authorizations",
        f"{EXPERIENCES}/photos",
        original,
        round_id=row["round_id"],
        content_type=OUTPUT_TYPE,
    )
    round_path = f"{EXPERIENCES}/rounds/{row['round_id']}"
    preview = send(
        client,
        "POST",
        f"{round_path}/previews",
        owner,
        {"photo_id": photo, "product_id": product, "product_version_id": version, "mode": "try_on"},
        expected=202,
        key=uuid4(),
    )
    _run_worker()
    preview_id = preview["preview_id"]
    preview = send(client, "GET", f"{round_path}/previews/{preview_id}", owner)
    assert (preview["status"], preview["width_px"], preview["height_px"]) == ("succeeded", 540, 720)
    assert client.get(preview["preview_url"]).status_code == 200
    receipt = send(
        client,
        "POST",
        f"{round_path}/confirm",
        owner,
        {"preview_id": preview_id},
        expected=201,
        key=uuid4(),
    )
    saved = send(client, "GET", f"{EXPERIENCES}/results/{receipt['result_id']}", owner)
    assert client.get(saved["image"]["image_url"]).content == encode_jpeg(
        decode_image(result, OUTPUT_TYPE)
    )
    assert receipt["remaining_benefit_count"] == 0

    monkeypatch.setattr(get_settings(), "product_experience_provider", "disabled")
    for url in (path, demo["person_image_url"], item["result_image_url"]):
        assert client.get(url).status_code == 404


def test_preview_limit_and_failure_return_the_reserved_slot(product_setup, monkeypatch):
    client, _, owner, _, row, balance, photo, product, version, _, _, _ = _round_setup(
        product_setup
    )
    route = f"{EXPERIENCES}/rounds/{row['round_id']}"
    body = {
        "photo_id": photo,
        "product_id": product,
        "product_version_id": version,
        "mode": "scene_composite",
    }
    submitted = []
    for remaining in range(19, -1, -1):
        item = send(client, "POST", f"{route}/previews", owner, body, expected=202, key=uuid4())
        assert item["preview_remaining"] == remaining
        submitted.append(item)
    rejected = send(client, "POST", f"{route}/previews", owner, body, expected=409, key=uuid4())
    assert (rejected["code"], rejected["preview_remaining"]) == ("preview_quota_exhausted", 0)
    with monkeypatch.context() as patch:

        def fail(*_args):
            raise BenefitError(422, "invalid_image", "模拟输入失败")

        patch.setattr(product_experience_worker, "_mock_images", fail)
        _run_worker()
    first = send(client, "GET", f"{route}/previews/{submitted[0]['preview_id']}", owner)
    assert (first["status"], first["preview_remaining"]) == ("failed", 1)
    _run_worker()
    second = send(client, "GET", f"{route}/previews/{submitted[1]['preview_id']}", owner)
    assert second["status"] == "succeeded"
    send(client, "POST", f"{route}/previews", owner, body, expected=202, key=uuid4())
    receipt = send(
        client,
        "POST",
        f"{route}/confirm",
        owner,
        {"preview_id": second["preview_id"]},
        expected=201,
        key=uuid4(),
    )
    cancelled = send(client, "GET", f"{route}/previews/{submitted[2]['preview_id']}", owner)
    assert (cancelled["status"], cancelled["preview_remaining"]) == ("cancelled", 0)
    assert receipt["remaining_benefit_count"] == 0
    with _database() as db:
        assert db.get(BenefitBalance, balance).used_count == 1


def test_image_validation_and_expired_round_cleanup(product_setup, monkeypatch):
    client, _, owner, _, row, balance, photo, product, version, _, _, _ = _round_setup(
        product_setup
    )
    path = f"{EXPERIENCES}/rounds/{row['round_id']}"
    request = {
        "round_id": row["round_id"],
        "filename": "fake.png",
        "content_type": "image/png",
        "size_bytes": 8,
    }
    auth = send(
        client, "POST", f"{EXPERIENCES}/photo-upload-authorizations", owner, request, expected=201
    )
    assert (
        client.put(
            auth["upload_url"], headers=auth["required_headers"], content=b"notimage"
        ).status_code
        == 200
    )
    rejected = send(
        client, "POST", f"{EXPERIENCES}/photos/{auth['photo_id']}/complete", owner, expected=422
    )
    assert rejected["code"] == "invalid_image"
    data = _png("green", (720, 960))
    duplicate = _upload(
        client,
        owner,
        f"{EXPERIENCES}/photo-upload-authorizations",
        f"{EXPERIENCES}/photos",
        data,
        round_id=row["round_id"],
    )
    assert duplicate == photo
    body = {
        "photo_id": photo,
        "product_id": product,
        "product_version_id": version,
        "mode": "try_on",
    }
    job = send(client, "POST", f"{path}/previews", owner, body, expected=202, key=uuid4())
    _run_worker()
    queued = send(client, "POST", f"{path}/previews", owner, body, expected=202, key=uuid4())
    storage = ObjectStorageService("http://testserver")
    deadline = now_utc() - timedelta(minutes=1)
    with _database() as db, db.begin():
        db.get(ProductExperienceRound, row["round_id"]).expires_at = deadline
    confirm = send(
        client,
        "POST",
        f"{path}/confirm",
        owner,
        {"preview_id": job["preview_id"]},
        expected=409,
        key=uuid4(),
    )
    assert confirm["code"] == "benefit_expired"
    with _database() as db:
        closed, _ = product_experience_worker.cleanup_product_experiences(db, storage)
    assert closed == 1
    assert (
        send(client, "GET", f"{path}/previews/{queued['preview_id']}", owner)["status"]
        == "cancelled"
    )
    closed_at = now_utc()
    monkeypatch.setattr(
        product_experience_worker, "now_utc", lambda: closed_at + timedelta(hours=3)
    )
    with _database() as db:
        _, removed = product_experience_worker.cleanup_product_experiences(db, storage)
        assert removed >= 2
        generated = db.scalars(
            select(MediaAsset).where(MediaAsset.purpose == "experience_generated")
        ).all()
        assert len(generated) == 2 and all(asset.is_del for asset in generated)
        assert db.get(BenefitBalance, balance).used_count == 0
