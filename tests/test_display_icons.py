"""固定 OSS 图标可以经既有权益字段保存，Mock 保留本地编码。"""

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.schemas.benefits import PackageItemInput

BASE = "https://mars-example.oss-rg-china-mainland.aliyuncs.com/meike/icons"


def test_icon_key_accepts_long_url_and_keeps_mock_codes(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "object_storage_display_icon_base_url", "")
    fields = {"service_version_id": 1, "quota_per_unit": 2}
    assert PackageItemInput(icon_key="mic", **fields).icon_key == "mic"
    assert PackageItemInput(icon_key=f"{BASE}/mic.png", **fields).icon_key == f"{BASE}/mic.png"
    assert len(f"{BASE}/mic.png") > 50
    monkeypatch.setattr(settings, "object_storage_display_icon_base_url", BASE + "/")
    assert PackageItemInput(icon_key="mic", **fields).icon_key == f"{BASE}/mic.png"
    assert PackageItemInput(**fields).icon_key is None


@pytest.mark.parametrize("value", (
    "http://example.com/icon.png", f"{BASE}/mic.png?signature=temporary",
    f"{BASE}/mic.png#part", f"{BASE}/{'a' * 501}.png",
))
def test_icon_key_rejects_unstable_or_oversized_urls(value):
    with pytest.raises(ValidationError):
        PackageItemInput(service_version_id=1, quota_per_unit=2, icon_key=value)
