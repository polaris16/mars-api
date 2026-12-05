"""[新增] Mock 换装的固定演示素材。"""

from pathlib import Path
from typing import Literal, NamedTuple

from fastapi import HTTPException

from app.core.config import get_settings
from app.services.product_media import PERSON_ORIGINAL_PREFIX, PRODUCT_ORIGINAL_PREFIX, product_storage

DemoImage = Literal[
    "person",
    "striped-knit",
    "result",
    "oat-hoodie",
    "oat-hoodie-result",
    "mint-cardigan",
    "mint-cardigan-result",
    "wide-jeans",
    "wide-jeans-result",
    "pleated-skirt",
    "pleated-skirt-result",
]
DEMO_DIRECTORY = Path(__file__).resolve().parents[1] / "assets" / "product-experience-demo"
DEMO_PERSON_DIGEST = "f2bdb81f710df5733213618f39915a90f16e4dfed755e171695b77883cb2da9a"
DEMO_PERSON_KEY = f"{PERSON_ORIGINAL_PREFIX}/samples/person.jpg"


class DemoProduct(NamedTuple):
    name: str
    category: str
    reference: DemoImage
    result: DemoImage
    reference_digest: str

    @property
    def code(self) -> str:
        return f"demo-20261205-try-on-{self.reference}"

    @property
    def reference_key(self) -> str:
        # [删除-旧] return f"products/try-on/{self.code}/{self.reference_digest}.jpg"
        return f"{PRODUCT_ORIGINAL_PREFIX}/{self.code}/{self.reference_digest}.jpg"


DEMO_PRODUCTS = (
    DemoProduct(
        "黑白条纹针织", "精选上装", "striped-knit", "result",
        "77d73c37b9c15f9452d6277f4776ae4fa94aa1c806e1bf689eee912d58392dc7",
    ),
    DemoProduct(
        "燕麦灰连帽卫衣", "潮流外套", "oat-hoodie", "oat-hoodie-result",
        "cd243e5a7ca5eaf30d8474d5b2e73833206eaaa7f2ee8dbff3b630fe636f4b3b",
    ),
    DemoProduct(
        "薄荷绿轻薄开衫", "潮流外套", "mint-cardigan", "mint-cardigan-result",
        "2c348a6ee91bc6b48d538b512535a776c2a2939e12c0c3d12d9f40347df9078f",
    ),
    DemoProduct(
        "浅蓝阔腿牛仔裤", "下装裤裙", "wide-jeans", "wide-jeans-result",
        "e8078dc7adcbc91e11fe7d221624647b7417dfe45d2c89eab3a9919a89e9d37a",
    ),
    DemoProduct(
        "米白百褶短裙", "下装裤裙", "pleated-skirt", "pleated-skirt-result",
        "45348c46cf586c5b4bbcc9f1d0c1bb4856134043391db7f2719eaf627f7e5188",
    ),
)


def demo_image_path(image: DemoImage) -> Path:
    return DEMO_DIRECTORY / f"{image}.jpg"


def cloud_demo_storage(storage):
    if not get_settings().product_experience_demo_prefix:
        return None
    target = product_storage(storage)
    if not target.target_code or target.sts is None:
        raise HTTPException(503, "云端换装演示需要配置阿里云 OSS 存储目标")
    return target


def demo_object_key(image: DemoImage) -> str:
    prefix = get_settings().product_experience_demo_prefix
    if image == "person":
        # [删除-旧] return f"{prefix}/person.jpg"
        return DEMO_PERSON_KEY
    for product in DEMO_PRODUCTS:
        if image == product.reference:
            return product.reference_key
        if image == product.result:
            return f"{prefix}/{product.code}-result.jpg"
    raise ValueError("未知的换装演示图片")
