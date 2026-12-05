"""[新增] Mock 换装的固定演示素材。"""

from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import Literal, NamedTuple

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


class DemoProduct(NamedTuple):
    name: str
    category: str
    reference: DemoImage
    result: DemoImage


DEMO_PRODUCTS = (
    DemoProduct("黑白条纹针织", "精选上装", "striped-knit", "result"),
    DemoProduct("燕麦灰连帽卫衣", "潮流外套", "oat-hoodie", "oat-hoodie-result"),
    DemoProduct("薄荷绿轻薄开衫", "潮流外套", "mint-cardigan", "mint-cardigan-result"),
    DemoProduct("浅蓝阔腿牛仔裤", "下装裤裙", "wide-jeans", "wide-jeans-result"),
    DemoProduct("米白百褶短裙", "下装裤裙", "pleated-skirt", "pleated-skirt-result"),
)


def demo_image_path(image: DemoImage) -> Path:
    return DEMO_DIRECTORY / f"{image}.jpg"


@cache
def demo_input_digests() -> tuple[str, dict[str, Path]]:
    """用实际文件摘要识别演示组合，个人照片仍使用通用 Mock。"""
    # [修改] 为每张参考图的内容摘要登记对应成图。
    person_digest = sha256(demo_image_path("person").read_bytes()).hexdigest()
    results = {
        sha256(demo_image_path(product.reference).read_bytes()).hexdigest(): demo_image_path(
            product.result
        )
        for product in DEMO_PRODUCTS
    }
    return person_digest, results
