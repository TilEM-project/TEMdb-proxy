from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from temdb.models import StorageDefault


class ProxyConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TEMDB_")

    base_url: str = "https://temdb.tilem.org"
    s3_server: str | None = None
    default_presigned_url_expiration: int = Field(default=3600, gt=0)
    default_storage: StorageDefault | None = None


config = ProxyConfig()
