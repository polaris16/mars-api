"""上传换装演示素材，或登记已经核验的 OSS 产品原图。"""

import argparse
from dataclasses import dataclass
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.database import SessionLocal
from app.models import MediaAsset, Product, ProductCategory, ProductImage, ProductVersion, User
from app.schemas.product_experience import MAX_UPLOAD_BYTES
from app.services.benefit_common import BenefitContext, active_row, new_row, now_utc, stamp
from app.services.object_storage_service import ObjectStorageService
from app.services.product_experience_demo import (
    DEMO_PERSON_DIGEST,
    DEMO_PRODUCTS,
    cloud_demo_storage,
    demo_image_path,
    demo_object_key,
)
from app.services.product_media import (
    CONFIRMED,
    OUTPUT_TYPE,
    PRODUCT_IMAGE,
    PRODUCT_ORIGINAL_PREFIX,
    decode_image,
    product_storage,
)


# 固定摘要避免原始样图被替换后误登记。
# [删除-旧] OSS_GARMENT_KEY = "2.jpg"
OSS_GARMENT_DIGEST = "a69ddd5ba3f01b1e3fcf75a888207be146295d7334926f0a9e251f3194129a0f"
OSS_GARMENT_CODE = "demo-20261205-try-on-gray-sports-jacket"
OSS_GARMENT_KEY = f"{PRODUCT_ORIGINAL_PREFIX}/{OSS_GARMENT_CODE}/{OSS_GARMENT_DIGEST}.jpg"
DEMO_CATEGORY_CODES = {
    "精选上装": "demo-try-on-tops",
    "潮流外套": "demo-try-on-outerwear",
    "下装裤裙": "demo-try-on-bottoms",
}


@dataclass(frozen=True)
class ProductOriginal:
    code: str
    name: str
    category: str
    key: str
    digest: str
    size: int
    width: int
    height: int


def _verified_originals(cloud) -> list[ProductOriginal]:
    sources = [
        (item.code, item.name, item.category, item.reference_key, item.reference_digest)
        for item in DEMO_PRODUCTS
    ]
    sources.append(
        (OSS_GARMENT_CODE, "灰色运动外套", "潮流外套", OSS_GARMENT_KEY, OSS_GARMENT_DIGEST)
    )
    originals = []
    for code, name, category, key, expected in sources:
        data = cloud.read_object(key, MAX_UPLOAD_BYTES, 30)
        if sha256(data).hexdigest() != expected:
            raise ValueError(f"OSS 产品原图与发布样图不一致：{code}")
        with decode_image(data, OUTPUT_TYPE) as image:
            width, height = image.size
            if not (256 <= width <= 2049 and 256 <= height <= 2049):
                raise ValueError(f"OSS 产品原图尺寸超出 Aidge 限制：{code}")
        originals.append(
            ProductOriginal(code, name, category, key, expected, len(data), width, height)
        )
    return originals


def _original_category(db, name, actor_id):
    # 同名启用分类可复用。按 ID 取首条，保证重复执行时的选择一致。
    category = db.scalar(
        select(ProductCategory)
        .where(
            ProductCategory.name == name,
            ProductCategory.is_enabled.is_(True),
            ProductCategory.is_del.is_(False),
        )
        .order_by(ProductCategory.id)
        .limit(1)
    )
    if category is None:
        category = new_row(ProductCategory, actor_id, code=DEMO_CATEGORY_CODES[name], name=name)
        db.add(category)
        db.flush()
    return category


def _original_asset(db, product, original, cloud, actor_id):
    # 已发布商品的历史版本和媒体 ID 保留，定位更新前必须核对内容指纹。
    destination = db.scalar(
        select(MediaAsset).where(MediaAsset.object_key == original.key).with_for_update()
    )
    asset = destination
    if product is not None:
        matches = db.execute(
            select(MediaAsset, ProductVersion.generation_modes)
            .join(ProductImage, ProductImage.media_asset_id == MediaAsset.id)
            .join(ProductVersion, ProductVersion.id == ProductImage.product_version_id)
            .join(ProductCategory, ProductCategory.id == ProductVersion.category_id)
            .where(
                ProductVersion.product_id == product.id,
                ProductVersion.status == "published",
                ProductVersion.is_del.is_(False),
                ProductCategory.is_enabled.is_(True),
                ProductCategory.is_del.is_(False),
                ProductImage.is_del.is_(False),
                ProductImage.is_cover.is_(True),
                ProductImage.is_reference.is_(True),
            )
            .with_for_update(of=MediaAsset)
        ).all()
        if len(matches) != 1:
            raise ValueError(f"已存在的商品版本或目标对象需要人工核对：{original.code}")
        asset, modes = matches[0]
        if "try_on" not in modes or (destination is not None and destination.id != asset.id):
            raise ValueError(f"已存在的商品版本或目标对象需要人工核对：{original.code}")
    if asset is not None and (
        asset.is_del
        or asset.purpose != PRODUCT_IMAGE
        or asset.upload_status not in CONFIRMED
        or asset.content_sha256 != original.digest
        or asset.size_bytes != original.size
        or asset.content_type != OUTPUT_TYPE
        or (asset.width_px, asset.height_px) != (original.width, original.height)
    ):
        raise ValueError(f"媒体记录与 OSS 产品原图不一致：{original.code}")
    location = {
        "object_key": original.key,
        "origin_url": cloud.origin_url(original.key),
        "storage_target_code": cloud.target_code,
        "storage_provider": cloud.provider,
        "storage_region": cloud.region,
        "bucket_name": cloud.bucket,
    }
    if asset is None:
        now = now_utc()
        asset = new_row(
            MediaAsset,
            actor_id,
            **location,
            uploaded_by_user_id=actor_id,
            purpose=PRODUCT_IMAGE,
            media_type="image",
            content_type=OUTPUT_TYPE,
            original_filename=original.key.rsplit("/", 1)[-1],
            expected_size_bytes=original.size,
            size_bytes=original.size,
            expected_sha256=original.digest,
            content_sha256=original.digest,
            width_px=original.width,
            height_px=original.height,
            upload_status="uploaded",
            uploaded_at=now,
            upload_expires_at=now,
        )
        db.add(asset)
        db.flush()
    elif any(getattr(asset, key) != value for key, value in location.items()):
        for key, value in location.items():
            setattr(asset, key, value)
        stamp(asset, actor_id)
    return asset


def register_product_originals(db, storage, actor_id: int) -> list[tuple[str, int, str]]:
    """核验六张云端原图后，在一个事务中登记产品目录。"""
    cloud = product_storage(storage)
    if cloud.sts is None or not cloud.target_code:
        raise ValueError("请先配置产品体验的阿里云 OSS 目标")
    originals = _verified_originals(cloud)
    records = []
    with db.begin():
        active_row(db, User, actor_id, lock=True)
        BenefitContext(db, actor_id).require_platform("admin", "ops")
        for index, original in enumerate(originals):
            product = db.scalar(
                select(Product).where(Product.code == original.code).with_for_update()
            )
            if product is not None and (product.is_del or not product.is_enabled):
                raise ValueError(f"已有产品被下架或删除：{original.code}")
            asset = _original_asset(db, product, original, cloud, actor_id)
            if product is None:
                category = _original_category(db, original.category, actor_id)
                product = new_row(Product, actor_id, code=original.code, sort_order=index)
                db.add(product)
                db.flush()
                version = new_row(
                    ProductVersion,
                    actor_id,
                    product_id=product.id,
                    version_no=1,
                    category_id=category.id,
                    name=original.name,
                    generation_modes=["try_on"],
                    status="published",
                    published_at=now_utc(),
                )
                db.add(version)
                db.flush()
                db.add(
                    new_row(
                        ProductImage,
                        actor_id,
                        product_version_id=version.id,
                        media_asset_id=asset.id,
                        is_cover=True,
                        is_reference=True,
                    )
                )
            records.append((original.code, product.id, asset.origin_url))
    return records


def _catalog_rows(db, *, lock=False):
    query = (
        select(Product.code, ProductVersion.id, MediaAsset)
        .join(ProductVersion, ProductVersion.product_id == Product.id)
        .join(ProductImage, ProductImage.product_version_id == ProductVersion.id)
        .join(MediaAsset, MediaAsset.id == ProductImage.media_asset_id)
        .where(
            Product.code.in_([product.code for product in DEMO_PRODUCTS]),
            Product.is_del.is_(False),
            Product.is_enabled.is_(True),
            ProductVersion.status == "published",
            ProductVersion.is_del.is_(False),
            ProductImage.is_del.is_(False),
            ProductImage.is_cover.is_(True),
            ProductImage.is_reference.is_(True),
            MediaAsset.purpose == PRODUCT_IMAGE,
            MediaAsset.is_del.is_(False),
            MediaAsset.upload_status.in_(CONFIRMED),
        )
        .order_by(Product.id)
    )
    if lock:
        query = query.with_for_update(of=(Product, ProductVersion, ProductImage, MediaAsset))
    rows = db.execute(query).all()
    if len(rows) != len(DEMO_PRODUCTS):
        raise ValueError("目标库缺少已发布的五件商品或对应的封面参考图")
    return {code: (version, asset) for code, version, asset in rows}


def _read_images():
    images = {}
    for name in ("person", *(image for item in DEMO_PRODUCTS for image in (item.reference, item.result))):
        data = demo_image_path(name).read_bytes()
        with decode_image(data, OUTPUT_TYPE) as image:
            if not all(256 <= side <= 2049 for side in image.size):
                raise ValueError(f"换装图片尺寸超出 Aidge 限制：{name}")
        images[name] = data
    if sha256(images["person"]).hexdigest() != DEMO_PERSON_DIGEST:
        raise ValueError("演示人物原照与发布样图不一致")
    for product in DEMO_PRODUCTS:
        if sha256(images[product.reference]).hexdigest() != product.reference_digest:
            raise ValueError(f"参考图与发布样图不一致：{product.code}")
    return images


def _locations(rows, images):
    locations = {}
    for product in DEMO_PRODUCTS:
        version, asset = rows[product.code]
        if (
            asset.content_sha256 != product.reference_digest
            or asset.content_type != OUTPUT_TYPE
            or asset.size_bytes != len(images[product.reference])
        ):
            raise ValueError(f"商品参考图与当前发布版本不一致：{product.code}")
        locations[product.code] = (
            version, asset.id, asset.storage_target_code, asset.storage_provider, asset.storage_region,
            asset.bucket_name, asset.object_key, asset.origin_url,
        )
    return locations


def _check_object(storage, key, data):
    try:
        size, content_type, digest, _ = storage.inspect_and_hash(key, len(data))
    except HTTPException as exc:
        if exc.status_code == 409:
            return False
        raise
    if size != len(data) or content_type != OUTPUT_TYPE or digest != sha256(data).hexdigest():
        raise ValueError(f"OSS 对象内容与本次导入的图片不一致：{key}")
    return True


def import_demo_images(db, storage, *, apply: bool):
    cloud = cloud_demo_storage(storage)
    if cloud is None:
        raise ValueError("请配置产品体验的阿里云 OSS 目标和演示目录")
    images = _read_images()
    with db.begin():
        before = _locations(_catalog_rows(db), images)
    objects = {demo_object_key(name): data for name, data in images.items()}
    if not apply:
        return len(objects), 0

    cloud.sts.require_no_versioning()
    for key, data in objects.items():
        if _check_object(cloud, key, data):
            continue
        try:
            cloud.write_generated_image(key, data, OUTPUT_TYPE)
        except HTTPException:
            # 并发导入或响应丢失时，以云端字节为准。
            if not _check_object(cloud, key, data):
                raise
        if not _check_object(cloud, key, data):
            raise ValueError(f"上传后未能验证 OSS 对象：{key}")

    changed = 0
    with db.begin():
        rows = _catalog_rows(db, lock=True)
        if _locations(rows, images) != before:
            raise ValueError("导入期间商品发布版本或存储定位发生变化，请重试")
        for product in DEMO_PRODUCTS:
            _, asset = rows[product.code]
            origin = cloud.origin_url(product.reference_key)
            if (
                asset.object_key == product.reference_key
                and asset.origin_url == origin
                and asset.storage_target_code == cloud.target_code
                and asset.storage_provider == cloud.provider
                and asset.storage_region == cloud.region
                and asset.bucket_name == cloud.bucket
            ):
                continue
            asset.object_key = product.reference_key
            asset.origin_url = origin
            asset.storage_target_code = cloud.target_code
            asset.storage_provider = cloud.provider
            asset.storage_region = cloud.region
            asset.bucket_name = cloud.bucket
            asset.updated_at = now_utc()
            changed += 1
    return len(objects), changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="执行上传和数据库更新，默认只核对配置与目录")
    parser.add_argument("--register-originals", action="store_true", help="核验并登记六张已有 OSS 原图")
    parser.add_argument("--actor-user-id", type=int, help="执行登记的有效运营或管理员账号 ID")
    args = parser.parse_args()
    if args.register_originals:
        if not args.apply:
            parser.error("--register-originals 需要同时指定 --apply")
        admin_ids = get_settings().benefit_bootstrap_admin_user_ids
        actor_id = args.actor_user_id
        if actor_id is None and len(admin_ids) == 1:
            actor_id = next(iter(admin_ids))
        if actor_id is None or actor_id < 1:
            parser.error("请通过 --actor-user-id 指定运营或管理员账号")
    try:
        with SessionLocal() as db:
            if args.register_originals:
                for code, product_id, url in register_product_originals(
                    db, ObjectStorageService(""), actor_id
                ):
                    print(f"{code} product_id={product_id} {url}")
                return
            objects, changed = import_demo_images(db, ObjectStorageService(""), apply=args.apply)
    except (ValueError, OSError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else f"{exc}"
        parser.exit(1, f"{detail}\n")
    except SQLAlchemyError:
        parser.exit(1, "无法读取或更新商品数据，请核对目标库配置和 Alembic 版本。\n")
    print(f"已核对 {objects} 个对象，更新 {changed} 张商品图。")


if __name__ == "__main__":
    main()
