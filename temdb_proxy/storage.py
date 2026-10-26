import os
from dataclasses import dataclass, field

import boto3
from botocore.client import BaseClient
from temdb.models import StorageDefault


@dataclass
class StorageConfig:
    s3_server: str | None = field(
        default_factory=lambda: os.environ.get("TEMDB_S3_SERVER")
    )
    default_presigned_url_expiration: int = field(
        default_factory=lambda: int(
            os.environ.get("TEMDB_DEFAULT_PRESIGNED_URL_EXPIRATION", "3600")
        )
    )
    default_storage: StorageDefault | None = field(
        default_factory=lambda: (
            StorageDefault.model_validate_json(os.environ["TEMDB_DEFAULT_STORAGE"])
            if "TEMDB_DEFAULT_STORAGE" in os.environ
            else None
        )
    )

    def __post_init__(self) -> None:
        if self.default_presigned_url_expiration <= 0:
            raise ValueError("TEMDB_DEFAULT_PRESIGNED_URL_EXPIRATION must be positive")


config = StorageConfig()


def s3_client() -> BaseClient:
    return boto3.client("s3", endpoint_url=config.s3_server)
