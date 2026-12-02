from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from temdb.client import TEMdbServerError
from temdb.models import (
    FileObject,
    FileObjectRequest,
    FileObjectResponse,
    SectionImage,
    SectionImages,
    StorageDefault,
    StorageProtocol,
)

from temdb_proxy.app import app, get_storage_client_manager, get_temdb_client


LOCAL_SERVER = "https://local-storage.example"
REMOTE_SERVER = "https://remote-storage.example"
SECTION_ID = "section"


def location(name: SectionImage, server: str = LOCAL_SERVER) -> FileObject:
    return FileObject(
        protocol=StorageProtocol.S3,
        server=server,
        bucket="images",
        key=f"/sections/{name.value}.tif",
    )


@pytest.fixture(params=list(SectionImage))
def section_api(request, monkeypatch):
    name = request.param

    section = SimpleNamespace(
        specimen_id="specimen",
        block_id="block",
        optical_images=SectionImages(
            post_pickup_image=None,
            post_dropoff_image=None,
            qc_image=None,
        ),
    )
    client = SimpleNamespace(
        section=SimpleNamespace(
            get=AsyncMock(return_value=section),
            get_image_url=AsyncMock(),
            put_image_url=AsyncMock(),
            delete_image=AsyncMock(),
            update=AsyncMock(),
        ),
        block=SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(default_storage=None)
            )
        ),
        request_headers={},
        request_headers_seen=[],
    )

    @asynccontextmanager
    async def use_headers(headers):
        previous_headers = client.request_headers.copy()
        client.request_headers.update(headers)
        try:
            yield
        finally:
            client.request_headers = previous_headers

    client.use_headers = use_headers

    async def get_section(*args, **kwargs):
        client.request_headers_seen.append(client.request_headers.copy())
        return section

    client.section.get.side_effect = get_section

    def get_url(location, expiration=None):
        return FileObjectResponse(
            url="https://signed.example/image",
            expiration=expiration or 3600,
            **location.model_dump(exclude={"expiration"}),
            hash="a" * 64,
        )

    def put_url(location):
        return FileObjectResponse(
            url="https://signed.example/upload",
            expiration=location.expiration or 3600,
            **location.model_dump(exclude={"expiration", "hash"}),
            hash=location.hash,
        )

    storage = MagicMock()
    storage.get_url = AsyncMock(side_effect=get_url)
    storage.put_url = AsyncMock(side_effect=put_url)
    storage.delete = AsyncMock()
    storage.finalize = MagicMock()

    monkeypatch.setattr("temdb_proxy.app.config.s3_server", LOCAL_SERVER)
    monkeypatch.setattr(
        "temdb_proxy.app.config.default_presigned_url_expiration", 3600
    )
    monkeypatch.setattr("temdb_proxy.app.config.default_storage", None)

    app.dependency_overrides[get_temdb_client] = lambda: client
    app.dependency_overrides[get_storage_client_manager] = lambda: storage
    try:
        with (
            patch("temdb_proxy.app.TEMdbUseKeyClient") as constructor,
            patch(
                "temdb_proxy.app.StorageClientManager",
                return_value=storage,
            ),
        ):
            constructor.return_value.__aenter__ = AsyncMock(return_value=client)
            constructor.return_value.__aexit__ = AsyncMock(return_value=False)
            with TestClient(app) as http:
                yield SimpleNamespace(
                    http=http,
                    name=name,
                    path=f"/sections/{SECTION_ID}/images/{name.value}",
                    section=section,
                    client=client,
                    storage=storage,
                )
    finally:
        app.dependency_overrides.clear()


def set_image(api: SimpleNamespace, server: str = LOCAL_SERVER) -> FileObject:
    image = location(api.name, server)
    setattr(api.section.optical_images, api.name.value, image)
    return image


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_named_endpoint_missing_image(section_api, method):
    response = section_api.http.request(method, section_api.path)
    assert response.status_code == 404
    assert section_api.name.value in response.json()["detail"]


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_named_endpoint_missing_section(section_api, method):
    section_api.client.section.get.side_effect = None
    section_api.client.section.get.return_value = None
    kwargs = {}
    if method == "POST":
        kwargs["json"] = {
            "key": f"/sections/{section_api.name.value}.tif",
            "hash": "a" * 64,
        }
    response = section_api.http.request(method, section_api.path, **kwargs)
    assert response.status_code == 404


def test_local_get_uses_expiration_and_api_headers(section_api):
    set_image(section_api)
    response = section_api.http.get(
        section_api.path,
        params={"expiration": 120},
        headers={
            "Authorization": "Bearer user-token",
            "X-API-Key": "user-key",
        },
    )

    assert response.status_code == 200
    assert response.json()["expiration"] == 120
    section_api.storage.get_url.assert_awaited_once_with(
        getattr(section_api.section.optical_images, section_api.name.value),
        120,
    )
    assert section_api.client.request_headers_seen == [
        {"Authorization": "Bearer user-token", "X-API-Key": "user-key"}
    ]


def test_local_get_uses_default_expiration(section_api):
    set_image(section_api)
    response = section_api.http.get(section_api.path)
    assert response.status_code == 200
    assert response.json()["expiration"] == 3600


def test_remote_get_delegates_with_image_name(section_api):
    set_image(section_api, REMOTE_SERVER)
    delegated = FileObjectResponse(
        url="https://remote.example/download",
        expiration=300,
        **location(section_api.name, REMOTE_SERVER).model_dump(),
        hash="a" * 64,
    )
    section_api.client.section.get_image_url.return_value = delegated

    response = section_api.http.get(
        section_api.path, params={"expiration": 300}
    )

    assert response.status_code == 200
    section_api.client.section.get_image_url.assert_awaited_once_with(
        SECTION_ID, section_api.name, expiration=300
    )
    section_api.storage.get_url.assert_not_awaited()


def test_local_delete_clears_only_named_image(section_api):
    deleted = set_image(section_api)
    preserved = location(SectionImage.POST_PICKUP)
    setattr(section_api.section.optical_images, "post_pickup_image", preserved)
    if section_api.name == SectionImage.POST_PICKUP:
        preserved = location(SectionImage.POST_PICKUP)

    response = section_api.http.delete(section_api.path)

    assert response.status_code == 204
    assert response.content == b""
    section_api.storage.delete.assert_awaited_once_with(deleted)
    update = section_api.client.section.update.await_args.kwargs["optical_images"]
    assert update[section_api.name.value] is None
    if section_api.name != SectionImage.POST_PICKUP:
        assert update["post_pickup_image"] == location(
            SectionImage.POST_PICKUP
        ).model_dump()


def test_remote_delete_delegates_with_image_name(section_api):
    set_image(section_api, REMOTE_SERVER)
    section_api.client.section.delete_image.return_value = None

    response = section_api.http.delete(section_api.path)

    assert response.status_code == 204
    section_api.client.section.delete_image.assert_awaited_once_with(
        SECTION_ID, section_api.name
    )
    section_api.storage.delete.assert_not_awaited()
    section_api.client.section.update.assert_not_awaited()


def test_local_post_uploads_and_records_metadata(section_api):
    response = section_api.http.post(
        section_api.path,
        json={
            "protocol": "s3",
            "server": LOCAL_SERVER,
            "bucket": "images",
            "key": f"/sections/{section_api.name.value}.tif",
            "hash": "a" * 64,
        },
    )

    assert response.status_code == 201
    assert response.json()["key"] == f"/sections/{section_api.name.value}.tif"
    section_api.storage.put_url.assert_awaited_once()
    section_api.client.section.update.assert_awaited_once()


def test_post_applies_block_storage_defaults(section_api):
    section_api.client.block.get.return_value = SimpleNamespace(
        default_storage=StorageDefault(
            protocol="s3",
            server=LOCAL_SERVER,
            bucket="block-images",
            expiration=90,
        )
    )

    response = section_api.http.post(
        section_api.path,
        json={"key": f"/sections/{section_api.name.value}.tif", "hash": "a" * 64},
    )

    assert response.status_code == 201
    assert response.json()["bucket"] == "block-images"
    assert response.json()["expiration"] == 90


def test_post_rejects_location_change(section_api):
    set_image(section_api)

    response = section_api.http.post(
        section_api.path,
        json={
            "protocol": "s3",
            "server": LOCAL_SERVER,
            "bucket": "images",
            "key": "/sections/different.tif",
            "hash": "a" * 64,
        },
    )

    assert response.status_code == 400
    section_api.storage.put_url.assert_not_awaited()
    section_api.client.section.update.assert_not_awaited()


def test_remote_post_delegates_with_original_request(section_api):
    body = {
        "protocol": "s3",
        "server": REMOTE_SERVER,
        "bucket": "images",
        "key": f"/sections/{section_api.name.value}.tif",
        "hash": "a" * 64,
    }
    delegated = FileObjectResponse(
        url="https://remote.example/upload",
        expiration=300,
        **FileObject.model_validate(location(section_api.name, REMOTE_SERVER)).model_dump(),
        hash="a" * 64,
    )
    section_api.client.section.put_image_url.return_value = delegated

    response = section_api.http.post(section_api.path, json=body)

    assert response.status_code == 201
    section_api.client.section.put_image_url.assert_awaited_once()
    section_api.storage.put_url.assert_not_awaited()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_local_unsupported_protocol(section_api, method):
    if method != "POST":
        set_image(section_api)
        getattr(
            section_api.section.optical_images,
            section_api.name.value,
        ).protocol = StorageProtocol.GCS

    kwargs = {}
    if method == "POST":
        kwargs["json"] = {
            "protocol": "gcs",
            "server": LOCAL_SERVER,
            "bucket": "images",
            "key": f"/sections/{section_api.name.value}.tif",
            "hash": "a" * 64,
        }
    response = section_api.http.request(method, section_api.path, **kwargs)

    assert response.status_code == 501
    section_api.client.section.update.assert_not_awaited()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_upstream_errors_preserve_status(section_api, method):
    section_api.client.section.get.side_effect = TEMdbServerError(
        "upstream unavailable", 503
    )
    kwargs = {}
    if method == "POST":
        kwargs["json"] = {
            "key": f"/sections/{section_api.name.value}.tif",
            "hash": "a" * 64,
        }
    response = section_api.http.request(method, section_api.path, **kwargs)
    assert response.status_code == 503
    assert response.json()["detail"] == "upstream unavailable"
