import pytest
from pydantic import ValidationError

from temdb_proxy.config import ProxyConfig


def test_proxy_config_reads_environment_settings(monkeypatch):
    monkeypatch.setenv("TEMDB_BASE_URL", "https://temdb.example")
    monkeypatch.setenv("TEMDB_S3_SERVER", "https://ceph.example")
    monkeypatch.setenv("TEMDB_DEFAULT_PRESIGNED_URL_EXPIRATION", "1800")
    monkeypatch.setenv(
        "TEMDB_DEFAULT_STORAGE",
        '{"protocol":"s3","server":"https://ceph.example","bucket":"images","expiration":3600}',
    )

    config = ProxyConfig()

    assert config.base_url == "https://temdb.example"
    assert config.s3_server == "https://ceph.example"
    assert config.default_presigned_url_expiration == 1800
    assert config.default_storage is not None
    assert config.default_storage.bucket == "images"


def test_proxy_config_defaults_temdb_base_url(monkeypatch):
    monkeypatch.delenv("TEMDB_BASE_URL", raising=False)

    assert ProxyConfig().base_url == "https://temdb.tilem.org"


def test_proxy_config_rejects_non_positive_expiration():
    with pytest.raises(ValidationError):
        ProxyConfig(default_presigned_url_expiration=0)
