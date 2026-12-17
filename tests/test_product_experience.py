"""[新增] 使用隔离数据库验证产品体验的完整调用链。"""

from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from json import dumps
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
import oss2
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
    BenefitGrant,
    BenefitOrderEvent,
    BenefitServiceOrder,
    MediaAsset,
    ProductExperiencePreview,
)
from app.services import aliyun_try_on, object_storage_service, product_experience_generation
from app.services.benefit_common import now_utc, utc
from app.services.object_storage_service import ObjectStorageService
from app.services.product_experience_demo import DEMO_PRODUCTS, demo_image_path, demo_object_key
from app.services.product_media import (
    OUTPUT_TYPE,
    PERSON_UPLOAD_PREFIX,
    PERSON_IMAGE,
    PRODUCT_IMAGE,
    PRODUCT_ORIGINAL_PREFIX,
    PRODUCT_RESULT_PREFIX,
    decode_image,
    decode_source_image,
    encode_jpeg,
)
from app.workers import import_product_demo
from app.workers.import_product_demo import import_demo_images
from test_benefit_flows import OPS, USER, benefits, configure, send
from test_user_relationships import RELATIONSHIPS, client, confirm_relationship

EXPERIENCES = "/api/product-experiences"


@pytest.fixture
def product_setup(benefits, monkeypatch):
    monkeypatch.setattr(get_settings(), "product_experience_provider", "mock")
    monkeypatch.setattr(get_settings(), "product_experience_aliyun_try_on_mode", "plus")
    monkeypatch.setattr(get_settings(), "product_experience_oss_integration_bypass", False)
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


def test_only_unversioned_product_experience_routes_are_exposed():
    from app.main import app

    paths = app.openapi()["paths"]
    exposed = {path for path in paths if "product-experience" in path}
    allowed = {
        f"{EXPERIENCES}/{suffix}"
        for suffix in (
            "quota", "photo-upload-authorizations", "photos/{photo_id}/complete",
            "photos/{photo_id}", "previews", "previews/{preview_id}", "mock-demo", "mock-demo/{image}",
        )
    }
    assert exposed == allowed
    assert set(paths[f"{EXPERIENCES}/previews"]) == {"get", "post"}


def test_portrait_confirmation_logs_storage_timeout_without_sensitive_data(
    product_setup, monkeypatch, caplog
):
    client, _, owner, *_ = configure(product_setup, 1, online=True)
    logger = "uvicorn.error.product_photo_upload"
    caplog.set_level("INFO", logger=logger)
    data = _png("green", (32, 32))
    filename = "private-portrait.png"
    auth = send(
        client, "POST", f"{EXPERIENCES}/photo-upload-authorizations", owner,
        {"filename": filename, "content_type": "image/png", "size_bytes": len(data)},
        expected=201,
    )
    assert client.put(auth["upload_url"], content=data, headers=auth["required_headers"]).is_success
    path = f"{EXPERIENCES}/photos/{auth['photo_id']}/complete"
    sensitive = "?example-signature=private"

    def timeout(*args):
        raise HTTPException(502, "storage unavailable") from TimeoutError(sensitive)

    with monkeypatch.context() as patch:
        patch.setattr(ObjectStorageService, "read_uploaded_object", timeout)
        send(client, "POST", path, owner, expected=502)
    send(client, "POST", path, owner)

    assert "stage=authorization outcome=succeeded" in caplog.text
    assert "stage=storage_read outcome=failed" in caplog.text
    assert "stage=storage_read outcome=succeeded" in caplog.text
    assert "stage=complete outcome=succeeded" in caplog.text
    assert f"photo_id={auth['photo_id']}" in caplog.text
    assert "cause=TimeoutError" in caplog.text
    assert filename not in caplog.text and sensitive not in caplog.text
    assert auth["upload_url"] not in caplog.text


def _database():
    return contextmanager(app.dependency_overrides[get_db])()


def _submit_preview(client, path, owner, payload, *, key):
    task = send(client, "POST", path, owner, payload, expected=202, key=key)
    assert task["status"] == "queued" and task["preview_url"] is None
    return task


def _run_queued_preview(client, path, owner, task):
    with _database() as db:
        assert product_experience_generation.run_next_preview(db, ObjectStorageService("http://testserver"))
    return send(client, "GET", f"{path}/{task['preview_id']}", owner)


def _upload(
    client, headers, auth_path, complete_prefix, data, *, content_type="image/png"
):
    filename = "example.jpg" if content_type == "image/jpeg" else "example.png"
    body = {"filename": filename, "content_type": content_type, "size_bytes": len(data)}
    key = "photo_id" if complete_prefix == f"{EXPERIENCES}/photos" else "asset_id"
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
    )["category_id"]
    send(client, "PATCH", f"{OPS}/product-categories/{category}", admin, {"sort_order": 3})
    product = send(client, "POST", f"{OPS}/products", admin, {"code": "red-shirt"}, expected=201)[
        "product_id"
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


# [新增] 验证价格跟随发布版本，旧运营端可以继续保存草稿。
def test_product_display_price_follows_published_version(product_setup):
    client, admin, owner, *_ = configure(product_setup, 1, online=True)
    product, _, draft, versions = _catalog(client, admin)
    listing = "/api/products?sort=default&paginate=true&page=1&page_size=20"
    item, = send(client, "GET", listing, owner)["items"]
    assert item["price_minor"] is None and item["currency"] == "CNY"

    for invalid in (-1, 2**63, 28900.5, "28900", True):
        send(client, "POST", versions, admin, {**draft, "price_minor": invalid}, expected=422)
    priced = send(client, "POST", versions, admin, {**draft, "price_minor": 28900}, expected=201)
    version = f"{versions}/{priced['product_version_id']}"
    assert send(client, "PUT", version, admin, draft)["price_minor"] == 28900
    assert send(client, "PUT", version, admin, {**draft, "price_minor": None})["price_minor"] is None
    assert send(client, "PUT", version, admin, {**draft, "price_minor": 0})["price_minor"] == 0
    send(client, "PUT", version, admin, {**draft, "price_minor": 28900})
    assert send(client, "GET", listing, owner)["items"][0]["price_minor"] is None
    send(client, "POST", f"{version}/publish", admin)

    card, = send(client, "GET", listing, owner)["items"]
    detail = send(client, "GET", f"/api/products/{product}", owner)
    for result in (card, detail):
        assert result["product_version_id"] == priced["product_version_id"]
        assert (result["price_minor"], result["currency"]) == (28900, "CNY")


def _experience_setup(benefits, *, reference_size=(80, 90), units=1):
    client, admin, owner, friend, enterprise, batch, _, _ = configure(benefits, units, online=True)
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
    photo = _upload(
        client,
        owner,
        f"{EXPERIENCES}/photo-upload-authorizations",
        f"{EXPERIENCES}/photos",
        _png("green", (720, 960)),
    )
    product, version, draft, versions = _catalog(client, admin, reference_size=reference_size)
    return (
        client,
        admin,
        owner,
        friend,
        balance,
        photo,
        product,
        version,
        draft,
        versions,
    )


@pytest.mark.parametrize("success", [True, False])
def test_aliyun_prepares_both_inputs_and_cleans_temporary_images(monkeypatch, success):
    settings = get_settings().model_copy(
        update={
            "product_experience_private_oss_uploads_enabled": False,
            "product_experience_oss_integration_bypass": True,
            "product_experience_aliyun_input_min_side": 100,
            "product_experience_aliyun_input_max_side": 300,
            "product_experience_aliyun_input_max_pixels": 40_000,
            "product_experience_aliyun_input_max_bytes": 18_000,
            "product_experience_aliyun_input_formats": ("jpeg",),
        }
    )
    objects = {"portrait.png": _png("purple", (50, 1000)), "reference.png": _png("orange", (1200, 1600))}
    originals = objects.copy()
    uploaded, deleted = [], []

    class Storage:
        def for_asset(self, asset):
            return self

        def read_object(self, key, max_bytes, timeout):
            return objects[key]

        def write_generated_image(self, key, data, content_type, *, private):
            assert private and key.startswith(f"{PERSON_UPLOAD_PREFIX}/normalized/")
            assert content_type == "image/jpeg" and len(data) <= 18_000
            with Image.open(BytesIO(data)) as image:
                assert 100 <= image.width <= 300 and 100 <= image.height <= 300
                assert image.width * image.height <= 40_000
            objects[key] = data
            uploaded.append(key)

        def create_read_url(self, key, ttl):
            assert key in objects
            return f"https://oss.example.com/{key}?signed=example"

        def delete_object(self, key):
            deleted.append(key)
            del objects[key]

    class Client:
        def __init__(self, config):
            pass

        def ai_try_on(self, request):
            assert urlsplit(request.model_image_url).path.lstrip("/") == uploaded[0]
            assert urlsplit(request.cloth_image_url).path.lstrip("/") == uploaded[1]
            return SimpleNamespace(body=SimpleNamespace(
                success=success, data=SimpleNamespace(image_url="https://example.aliyuncs.com/result.jpg"),
                request_id="request-id",
            ))

    def asset(key, purpose, width, height):
        return SimpleNamespace(object_key=key, purpose=purpose, width_px=width, height_px=height,
                               content_type="image/png", size_bytes=len(objects[key]),
                               content_sha256=sha256(objects[key]).hexdigest())

    monkeypatch.setattr(aliyun_try_on, "is_configured", lambda _: True)
    monkeypatch.setattr(aliyun_try_on, "Client", Client)
    monkeypatch.setattr(aliyun_try_on, "_download_result", lambda *_: b"result")
    photo = asset("portrait.png", PERSON_IMAGE, 50, 1000)
    reference = asset("reference.png", PRODUCT_IMAGE, 1200, 1600)
    if success:
        assert aliyun_try_on.generate(settings, Storage(), photo, reference) == (b"result", "request-id")
    else:
        with pytest.raises(HTTPException) as exc:
            aliyun_try_on.generate(settings, Storage(), photo, reference)
        assert exc.value.status_code == 502
    assert len(uploaded) == 2 and set(deleted) == set(uploaded)
    assert objects == originals


@pytest.mark.parametrize("fmt", ["bmp", "webp"])
def test_try_on_source_accepts_provider_image_formats(fmt):
    raw = BytesIO()
    Image.new("RGB", (300, 320), "white").save(raw, format=fmt.upper())
    with decode_source_image(raw.getvalue(), f"image/{fmt}", PERSON_IMAGE) as image:
        assert image.size == (300, 320)


def test_aliyun_input_compresses_under_size_limit():
    settings = get_settings().model_copy(
        update={
            "product_experience_aliyun_input_max_bytes": 8_000,
            "product_experience_aliyun_input_formats": ("jpeg",),
        }
    )
    with Image.effect_noise((800, 800), 80).convert("RGB") as input_image:
        data, fmt = aliyun_try_on._normalized_input(settings, input_image)
    with Image.open(BytesIO(data)) as image:
        assert fmt == "jpeg" and len(data) <= 8_000
        assert 256 <= image.width < 800 and image.width == image.height


def test_aliyun_try_on_sends_signed_urls_and_persists_one_generation(product_setup, monkeypatch):
    """[新增] 使用真实签名逻辑与模拟 SDK 验证提交、成图、失败和权益计数。"""
    client, _, owner, _, balance, photo, product, version, *_ = _experience_setup(
        product_setup, reference_size=(320, 360)
    )
    with _database() as db, db.begin():
        db.get(BenefitBalance, balance).granted_count = 2
    route = EXPERIENCES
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
        process = product_experience_generation.process_preview
        cloud.setattr(product_experience_generation, "process_preview",
                      lambda db, storage, claim: process(db, mock_storage, claim))
        send(
            client, "POST", f"{route}/previews", owner,
            {**payload, "mode": "scene_composite"}, expected=409, key=uuid4(),
        )
        key = uuid4()
        path = f"{route}/previews"
        first = _submit_preview(client, path, owner, payload, key=key)
        assert _submit_preview(client, path, owner, payload, key=key)["preview_id"] == first["preview_id"]
        assert calls == []
        _run_queued_preview(client, path, owner, first)
        second = _submit_preview(client, path, owner, payload, key=uuid4())
        _run_queued_preview(client, path, owner, second)

    assert len(calls) == 2
    for request in calls:
        assert set(request) == {"ModelImageUrl", "ClothImageUrl", "Resolution", "Mode", "TryonType"}
        assert request["Resolution"] == "1K"
        assert request["Mode"] == "plus"
        assert request["TryonType"] == "singletryon"
        assert request["ModelImageUrl"] != request["ClothImageUrl"]
        for field in ("ModelImageUrl", "ClothImageUrl"):
            parts = urlsplit(request[field])
            assert parts.scheme == "https" and parts.hostname == "oss.example.com"
            assert "X-Amz-Signature=" in parts.query
    ready = send(client, "GET", f"{route}/previews/{first['preview_id']}", owner)
    assert (ready["status"], ready["width_px"], ready["height_px"]) == ("succeeded", 768, 1024)
    failed = send(client, "GET", f"{route}/previews/{second['preview_id']}", owner)
    assert failed["status"] == "failed"
    with _database() as db:
        job = db.get(ProductExperiencePreview, first["preview_id"])
        assert job.model_code == aliyun_try_on.MODEL and job.provider_job_id == "provider-request-123"
        output = db.get(MediaAsset, job.output_asset_id)
        assert (output.width_px, output.height_px) == (768, 1024)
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
def test_mock_demo_images_use_the_worker(
    product_setup, monkeypatch, name, category, reference_name, result_name
):
    client, admin, owner, _, balance, _, product, _, draft, versions = _experience_setup(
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
        content_type=OUTPUT_TYPE,
    )
    round_path = EXPERIENCES
    task = _submit_preview(
        client,
        f"{round_path}/previews",
        owner,
        {"photo_id": photo, "product_id": product, "product_version_id": version, "mode": "try_on"},
        key=uuid4(),
    )
    preview = _run_queued_preview(client, f"{round_path}/previews", owner, task)
    assert preview["status"] == "succeeded"
    assert client.get(preview["preview_url"]).content == encode_jpeg(decode_image(result, OUTPUT_TYPE))
    assert preview["quota"]["remaining_benefit_count"] == 0

    monkeypatch.setattr(get_settings(), "product_experience_provider", "disabled")
    for url in (path, demo["person_image_url"], item["result_image_url"]):
        assert client.get(url).status_code == 404


def test_cloud_catalog_import_mock_and_aidge_share_native_oss(product_setup, monkeypatch):
    client, admin, owner, _, balance, *_ = _experience_setup(product_setup)
    with _database() as db, db.begin():
        db.get(BenefitBalance, balance).granted_count = 3
    category = send(
        client, "POST", f"{OPS}/product-categories", admin,
        {"code": "oss-test", "name": "OSS"}, expected=201,
    )["category_id"]
    catalog = {}
    for sample in DEMO_PRODUCTS:
        product = send(
            client, "POST", f"{OPS}/products", admin, {"code": sample.code}, expected=201,
        )["product_id"]
        reference = _upload(
            client, admin, f"{OPS}/product-images/upload-authorizations",
            f"{OPS}/product-images", demo_image_path(sample.reference).read_bytes(),
            content_type=OUTPUT_TYPE,
        )
        versions = f"{OPS}/products/{product}/versions"
        version = send(
            client, "POST", versions, admin,
            {
                "category_id": category,
                "name": sample.name,
                "generation_modes": ["try_on"],
                "images": [{"media_asset_id": reference, "is_cover": True}],
            },
            expected=201,
        )["product_version_id"]
        send(client, "POST", f"{versions}/{version}/publish", admin)
        catalog[sample.code] = (product, version, reference)

    cloud_objects = {}
    writes = []
    reads = []
    sdk_calls = []
    target = {
        "mode": "s3", "provider": "aliyun_oss", "upload_authorization": "sts",
        "region": "cn-beijing", "bucket": "test-product",
        "endpoint_url": "https://oss-cn-beijing.aliyuncs.com",
        "access_key_id": "test-storage-id", "secret_access_key": "test-storage-secret",
        "sts_endpoint": "sts.cn-beijing.aliyuncs.com", "sts_role_arn": "acs:ram::123:role/test",
    }
    hostname = "test-product.oss-cn-beijing.aliyuncs.com"

    def object_key(url):
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.hostname == hostname
        assert "x-oss-signature=" in parts.query
        return unquote(parts.path).lstrip("/")

    def oss_request(request, *, timeout):
        key = object_key(request.full_url)
        if request.get_method() == "PUT":
            assert request.get_header("X-oss-forbid-overwrite") == "true"
            if key.startswith(f"{PRODUCT_RESULT_PREFIX}/"):
                assert request.get_header("X-oss-object-acl") == "private"
            assert key not in cloud_objects
            cloud_objects[key] = request.data
            writes.append(key)
            return BytesIO()
        if key not in cloud_objects:
            raise HTTPError(request.full_url, 404, "missing", {}, BytesIO())
        reads.append(key)
        response = BytesIO(cloud_objects[key])
        response.headers = {"Content-Type": OUTPUT_TYPE}
        return response

    monkeypatch.setattr(oss2.Bucket, "get_bucket_versioning", lambda self: SimpleNamespace(status=None))
    monkeypatch.setattr(object_storage_service, "urlopen", oss_request)
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_v2_targets", SecretStr(dumps({"oss-test": target})))
    monkeypatch.setattr(settings, "object_storage_meike_target_code", "oss-test")
    monkeypatch.setattr(settings, "product_experience_storage_target", "old-target")
    monkeypatch.setattr(
        settings, "product_experience_demo_prefix", "meike/eshop/default/try-on-demo"
    )
    storage = ObjectStorageService("http://testserver")

    with _database() as db:
        assert import_demo_images(db, storage, apply=False) == (11, 0)
        assert writes == []
        assert import_demo_images(db, storage, apply=True) == (11, 5)
        assert import_demo_images(db, storage, apply=True) == (11, 0)
    assert len(writes) == 11
    manifest = client.get(f"{EXPERIENCES}/mock-demo").json()
    assert object_key(manifest["person_image_url"]) == demo_object_key("person")
    assert len(manifest["products"]) == 5
    redirect = client.get(f"{EXPERIENCES}/mock-demo/result", follow_redirects=False)
    assert redirect.status_code == 307
    assert object_key(redirect.headers["Location"]) == demo_object_key("result")
    for sample, item in zip(DEMO_PRODUCTS, manifest["products"], strict=True):
        product, version, reference = catalog[sample.code]
        assert object_key(item["product_image_url"]) == sample.reference_key
        assert object_key(item["result_image_url"]) == demo_object_key(sample.result)
        listed = send(client, "GET", f"/api/products/{product}", owner)
        assert listed["product_version_id"] == version
        assert object_key(listed["cover"]["image_url"]) == sample.reference_key
        with _database() as db:
            asset = db.get(MediaAsset, reference)
            assert asset.origin_url == f"https://{hostname}/{sample.reference_key}"
            assert asset.storage_target_code == "oss-test"

    # [新增] 复用五个已发布版本，追加现成的 OSS 外套图，并验证重复登记。
    jacket_key = import_product_demo.OSS_GARMENT_KEY
    with Image.new("RGB", (800, 800), "gray") as garment:
        cloud_objects[jacket_key] = encode_jpeg(garment)
    monkeypatch.setattr(
        import_product_demo, "OSS_GARMENT_DIGEST", sha256(cloud_objects[jacket_key]).hexdigest()
    )
    admin_id = next(iter(get_settings().benefit_bootstrap_admin_user_ids))
    with _database() as db:
        originals = import_product_demo.register_product_originals(db, storage, admin_id)
        assert len(originals) == 6
        assert [product_id for _, product_id, _ in originals[:5]] == [
            product_id for product_id, _, _ in catalog.values()
        ]
        assert import_product_demo.register_product_originals(db, storage, admin_id) == originals
    _, jacket_id, jacket_url = originals[-1]
    assert jacket_key.startswith(f"{PRODUCT_ORIGINAL_PREFIX}/")
    assert jacket_url == f"https://{hostname}/{jacket_key}"
    jacket = send(client, "GET", f"/api/products/{jacket_id}", owner)
    assert jacket["name"] == "灰色运动外套"
    assert jacket["generation_modes"] == ["try_on"]
    assert object_key(jacket["cover"]["image_url"]) == jacket_key
    assert len(writes) == 11

    sample = DEMO_PRODUCTS[1]
    product, version, _ = catalog[sample.code]
    original = demo_image_path("person").read_bytes()
    authorization_path = f"{EXPERIENCES}/photo-upload-authorizations"
    photo_body = {
        "filename": "person.jpg",
        "content_type": OUTPUT_TYPE,
        "size_bytes": len(original),
    }
    blocked = send(client, "POST", authorization_path, owner, photo_body, expected=503)
    assert blocked["code"] == "photo_storage_not_private"
    monkeypatch.setattr(settings, "product_experience_oss_integration_bypass", True)
    upload = send(
        client, "POST", authorization_path, owner, photo_body,
        expected=201,
    )
    key = object_key(upload["upload_url"])
    assert key.startswith(f"{PERSON_UPLOAD_PREFIX}/")
    assert upload["required_headers"] == {
        "Content-Type": OUTPUT_TYPE,
        "x-oss-forbid-overwrite": "true",
        "x-oss-object-acl": "private",
    }
    cloud_objects[key] = original
    reads.clear()
    photo = send(client, "POST", f"{EXPERIENCES}/photos/{upload['photo_id']}/complete", owner)
    assert object_key(photo["image_url"]) == key
    assert reads == [key]
    replay = send(client, "POST", f"{EXPERIENCES}/photos/{upload['photo_id']}/complete", owner)
    assert replay["photo_id"] == photo["photo_id"] and reads == [key]
    route = f"{EXPERIENCES}/previews"
    payload = {
        "photo_id": photo["photo_id"], "product_id": product,
        "product_version_id": version, "mode": "try_on",
    }

    class AidgeClient:
        def __init__(self, config):
            assert config.access_key_id == "test-aidge-id"

        def ai_try_on(self, request):
            sdk_calls.append(request.to_map())
            return SimpleNamespace(body=SimpleNamespace(
                success=True, request_id="cloud-test", data=SimpleNamespace(image_url="https://example.aliyuncs.com/result.jpg"),
            ))

    monkeypatch.setattr(aliyun_try_on, "Client", AidgeClient)
    mock_job = _submit_preview(client, route, owner, payload, key=uuid4())
    _run_queued_preview(client, route, owner, mock_job)
    assert sdk_calls == []
    with _database() as db:
        job = db.get(ProductExperiencePreview, mock_job["preview_id"])
        output = db.get(MediaAsset, job.output_asset_id)
        expected = encode_jpeg(decode_image(cloud_objects[demo_object_key(sample.result)], OUTPUT_TYPE))
        assert cloud_objects[output.object_key] == expected
        assert output.storage_target_code == "oss-test"
        assert db.get(BenefitBalance, balance).used_count == 1

    monkeypatch.setattr(settings, "product_experience_provider", "aliyun_aidge")
    monkeypatch.setattr(settings, "product_experience_aliyun_access_key_id", "test-aidge-id")
    monkeypatch.setattr(settings, "product_experience_aliyun_access_key_secret", SecretStr("test-aidge-secret"))
    monkeypatch.setattr(aliyun_try_on, "_download_result", lambda *_: expected)
    real_job = _submit_preview(client, route, owner, payload, key=uuid4())
    _run_queued_preview(client, route, owner, real_job)
    assert len(sdk_calls) == 1
    assert object_key(sdk_calls[0]["ModelImageUrl"]) == key
    assert object_key(sdk_calls[0]["ClothImageUrl"]) == sample.reference_key
    assert sdk_calls[0]["Mode"] == "plus"
    assert sdk_calls[0]["TryonType"] == "singletryon"
    assert sdk_calls[0]["Resolution"] == "1K"
    assert "PoseTemplateUrl" not in sdk_calls[0] and "ModelTemplateUrl" not in sdk_calls[0]
    ready = send(client, "GET", f"{route}/{real_job['preview_id']}", owner)
    assert ready["status"] == "succeeded"
    assert object_key(ready["preview_url"]) in cloud_objects
    assert object_key(ready["preview_url"]).startswith(f"{PRODUCT_RESULT_PREFIX}/")

    with _database() as db, db.begin():
        asset = db.get(MediaAsset, photo["photo_id"])
        assert asset.purge_after - asset.uploaded_at == timedelta(days=7)
        asset.purge_after = now_utc() - timedelta(seconds=1)
    expired = send(client, "POST", route, owner, payload, expected=409, key=uuid4())
    assert expired["code"] == "photo_expired"


def test_portrait_upload_requires_native_oss_signature_for_aliyun(product_setup, monkeypatch):
    client, admin, owner, *_ = configure(product_setup, 1, online=True)
    settings = get_settings()
    endpoint = "https://oss-rg-china-mainland.aliyuncs.com"
    monkeypatch.setattr(settings, "object_storage_mode", "s3")
    monkeypatch.setattr(settings, "object_storage_provider", "s3")
    monkeypatch.setattr(settings, "object_storage_endpoint_url", endpoint)
    monkeypatch.setattr(settings, "object_storage_bucket", "test-product")
    monkeypatch.setattr(settings, "object_storage_access_key_id", "test-id")
    monkeypatch.setattr(settings, "object_storage_secret_access_key", SecretStr("test-secret"))
    monkeypatch.setattr(settings, "object_storage_v2_targets", SecretStr("{}"))
    monkeypatch.setattr(settings, "object_storage_v2_aliyun_target_code", None)
    path = f"{EXPERIENCES}/photo-upload-authorizations"
    photo = {"filename": "person.jpg", "content_type": "image/jpeg", "size_bytes": 512}
    assert send(client, "POST", path, owner, photo, expected=503)["code"] == (
        "product_oss_target_required"
    )

    monkeypatch.setattr(settings, "object_storage_v2_aliyun_target_code", "aliyun-test")
    monkeypatch.setattr(settings, "object_storage_aliyun_oss_endpoint_url", endpoint)
    monkeypatch.setattr(settings, "object_storage_aliyun_oss_region", "rg-china-mainland")
    monkeypatch.setattr(settings, "object_storage_aliyun_oss_bucket", "test-product")
    monkeypatch.setattr(settings, "object_storage_aliyun_access_key_id", "test-id")
    monkeypatch.setattr(settings, "object_storage_aliyun_access_key_secret", SecretStr("test-secret"))
    monkeypatch.setattr(settings, "object_storage_aliyun_sts_role_arn", "acs:ram::123:role/test")
    monkeypatch.setattr(settings, "product_experience_private_oss_uploads_enabled", False)
    assert send(client, "POST", path, owner, photo, expected=503)["code"] == "photo_storage_not_private"

    monkeypatch.setattr(settings, "product_experience_private_oss_uploads_enabled", True)
    monkeypatch.setattr(oss2.Bucket, "get_bucket_versioning", lambda self: SimpleNamespace(status=None))
    upload = send(client, "POST", path, owner, photo, expected=201)
    url = urlsplit(upload["upload_url"])
    assert url.hostname == "test-product.oss-rg-china-mainland.aliyuncs.com"
    assert url.path.startswith(f"/{PERSON_UPLOAD_PREFIX}/") and "x-oss-signature=" in url.query
    assert upload["required_headers"] == {
        "Content-Type": "image/jpeg", "x-oss-forbid-overwrite": "true", "x-oss-object-acl": "private",
    }
    with _database() as db:
        asset = db.get(MediaAsset, upload["photo_id"])
        assert asset.storage_target_code == "aliyun-test"


# [新增] 覆盖自动扣次、跨次恢复、旧接口隔离和成图清理。
def test_automatic_previews_charge_once_and_expire_output(product_setup, monkeypatch):
    client, _, owner, friend, balance_id, photo, product, version, *_ = _experience_setup(
        product_setup, units=2
    )
    monkeypatch.setattr(get_settings(), "product_experience_output_retention_days", 3)
    with _database() as db, db.begin():
        db.get(BenefitBalance, balance_id).granted_count = 2
    body = {"photo_id": photo, "product_id": product, "product_version_id": version}
    path = f"{EXPERIENCES}/previews"
    key = uuid4()
    first_task = _submit_preview(client, path, owner, body, key=key)
    first = _run_queued_preview(client, path, owner, first_task)
    assert first["status"] == "succeeded" and client.get(first["preview_url"]).is_success
    assert first["quota"]["remaining_benefit_count"] == 1
    second_task = _submit_preview(client, path, owner, body, key=uuid4())
    second = _run_queued_preview(client, path, owner, second_task)
    replay = send(client, "POST", path, owner, body, key=key)
    assert replay["preview_id"] == first["preview_id"]
    assert replay["quota"]["remaining_benefit_count"] == 0
    send(client, "GET", f"{path}/{first['preview_id']}", friend, expected=404)
    assert send(
        client, "POST", path, owner, body, expected=409, key=uuid4()
    )["code"] == "benefit_quota_exhausted"
    conflict = send(
        client, "POST", path, owner, {**body, "mode": "scene_composite"}, expected=409, key=key
    )
    assert conflict["code"] == "idempotency_conflict"
    listing = send(client, "GET", f"{path}?status=succeeded&page_size=1", owner)
    assert (listing["total"], listing["items"][0]["preview_id"]) == (2, second["preview_id"])
    with _database() as db:
        with db.begin():
            balance = db.get(BenefitBalance, balance_id)
            assert (balance.reserved_count, balance.used_count) == (0, 2)
            orders = db.scalars(select(BenefitServiceOrder)).all()
            assert len(orders) == 2 and all(order.status == "completed" for order in orders)
            job = db.get(ProductExperiencePreview, first["preview_id"])
            asset = db.get(MediaAsset, job.output_asset_id)
            assert asset.purge_after - job.finished_at == timedelta(days=3)
            asset.purge_after = now_utc() - timedelta(seconds=1)
        _, deleted = product_experience_generation.cleanup_product_experiences(
            db, ObjectStorageService("http://testserver")
        )
        assert deleted == 1
    cleaned = send(client, "GET", f"{path}/{first['preview_id']}", owner)
    assert cleaned["status"] == "succeeded" and cleaned["preview_url"] is None


def test_worker_retries_temporary_failure_without_charging(product_setup, monkeypatch):
    client, _, owner, _, balance_id, photo, product, version, *_ = _experience_setup(product_setup)
    body = {"photo_id": photo, "product_id": product, "product_version_id": version}
    path = f"{EXPERIENCES}/previews"
    key = uuid4()
    calls = []

    def reject(*args):
        calls.append(args)
        raise HTTPException(502, "mock failure")

    with monkeypatch.context() as patch:
        patch.setattr(product_experience_generation, "_mock_images", reject)
        task = _submit_preview(client, path, owner, body, key=key)
        for expected in ("queued", "queued", "failed"):
            failed = _run_queued_preview(client, path, owner, task)
            assert failed["status"] == expected
            if expected == "queued":
                with _database() as db, db.begin():
                    job = db.get(ProductExperiencePreview, task["preview_id"])
                    assert utc(job.next_attempt_at) > now_utc()
                    job.next_attempt_at = now_utc() - timedelta(seconds=1)
        replay = send(client, "POST", path, owner, body, key=key)
    assert failed == replay and failed["quota"]["remaining_benefit_count"] == 1
    assert len(calls) == 3
    with _database() as db:
        balance = db.get(BenefitBalance, balance_id)
        assert (balance.reserved_count, balance.used_count) == (0, 0)
    next_task = _submit_preview(client, path, owner, body, key=uuid4())
    assert _run_queued_preview(client, path, owner, next_task)["status"] == "succeeded"


def test_preview_worker_uses_earliest_grant(product_setup):
    client, admin, owner, _, old_balance_id, photo, product, version, *_ = _experience_setup(
        product_setup, units=2
    )
    issued = send(
        client, "POST", "/api/enterprises/1/benefit-purchases/1/issues", admin,
        {"items": [{"recipient_phone": "13800000002"}]}, expected=201, key=uuid4(),
    )
    grant_id = issued["items"][0]["grant_id"]
    grant = send(
        client, "POST", f"{USER}/benefit-claims", owner, {"grant_id": grant_id}, expected=201
    )
    early_balance_id = grant["cards"][0]["balance_id"]
    with _database() as db, db.begin():
        now = now_utc()
        db.get(BenefitGrant, grant_id).valid_until = now + timedelta(days=1)
    body = {"photo_id": photo, "product_id": product, "product_version_id": version}
    path = f"{EXPERIENCES}/previews"
    task = _submit_preview(client, path, owner, body, key=uuid4())
    first = _run_queued_preview(client, path, owner, task)
    assert first["quota"]["remaining_benefit_count"] == 1
    with _database() as db:
        early = db.get(BenefitBalance, early_balance_id)
        old = db.get(BenefitBalance, old_balance_id)
        assert (early.used_count, early.reserved_count, old.used_count, old.reserved_count) == (1, 0, 0, 0)


def test_last_credit_is_checked_after_generation(product_setup, monkeypatch):
    client, _, owner, _, balance_id, photo, product, version, *_ = _experience_setup(product_setup)
    body = {"photo_id": photo, "product_id": product, "product_version_id": version}
    path = f"{EXPERIENCES}/previews"
    key = uuid4()
    generate = product_experience_generation._mock_images
    completed = []

    def generate_with_overlap(*args):
        if not completed:
            completed.append(None)
            with _database() as db:
                balance = db.get(BenefitBalance, balance_id)
                assert (balance.reserved_count, balance.used_count) == (0, 0)
            replay = send(client, "POST", path, owner, body, expected=202, key=key)
            assert replay["status"] == "processing"
            other = _submit_preview(client, path, owner, body, key=uuid4())
            completed[0] = _run_queued_preview(client, path, owner, other)
        return generate(*args)

    monkeypatch.setattr(product_experience_generation, "_mock_images", generate_with_overlap)
    task = _submit_preview(client, path, owner, body, key=key)
    rejected = _run_queued_preview(client, path, owner, task)
    assert completed[0]["status"] == "succeeded"
    assert rejected["error_code"] == "benefit_quota_exhausted" and rejected["preview_url"] is None
    with _database() as db:
        balance = db.get(BenefitBalance, balance_id)
        assert (balance.reserved_count, balance.used_count) == (0, 1)


def test_interrupted_preview_expires_without_charging(product_setup):
    client, _, owner, _, balance_id, photo, product, version, *_ = _experience_setup(product_setup)
    body = {"photo_id": photo, "product_id": product, "product_version_id": version}
    path = f"{EXPERIENCES}/previews"
    key = uuid4()
    pending = _submit_preview(client, path, owner, body, key=key)
    with _database() as db:
        claim = product_experience_generation.claim_preview(db)
        assert claim[0] == pending["preview_id"]
        with db.begin():
            job = db.get(ProductExperiencePreview, pending["preview_id"])
            job.lease_until = now_utc() - timedelta(seconds=1)
        assert send(client, "GET", f"{path}?status=processing", owner)["total"] == 0
        assert send(client, "GET", f"{path}?status=failed", owner)["total"] == 1
        product_experience_generation.cleanup_product_experiences(db, ObjectStorageService("http://testserver"))
        job = db.get(ProductExperiencePreview, pending["preview_id"])
        balance = db.get(BenefitBalance, balance_id)
        assert job.status == "failed" and (balance.reserved_count, balance.used_count) == (0, 0)
    replay = send(client, "POST", path, owner, body, key=key)
    assert replay["error_code"] == "preview_execution_expired"
