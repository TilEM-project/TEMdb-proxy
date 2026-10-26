import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from fastapi.testclient import TestClient
from fastapi import HTTPException
from temdb.client import TEMdbServerError
from temdb.models import FileObject, FileObjectResponse, StorageDefault, StorageProtocol

from temdb_proxy.app import app, get_temdb_client

LOCAL_SERVER = "https://local-storage.example"
REMOTE_SERVER = "https://remote-storage.example"


@pytest.mark.parametrize("handler_name,method,remote,new_image", [
    ("tile_image_get_url", "get_tile", False, False),
    ("tile_image_get_url", "get_image_url", True, False),
    ("delete_tile_image", "get_tile", False, False),
    ("delete_tile_image", "delete_image", True, False),
    ("delete_tile_image", "update_tile", False, False),
    ("tile_image_put_url", "get_tile", False, False),
    ("tile_image_put_url", "get", False, True),
    ("tile_image_put_url", "dataset.get", False, True),
    ("tile_image_put_url", "put_image_url", True, False),
    ("tile_image_put_url", "update_tile", False, False),
])
def test_tile_calls_translate_errors_without_global_handler(
    monkeypatch, handler_name, method, remote, new_image
):
    from temdb_proxy import app as app_module
    from temdb.models import FileObjectRequest

    client = MagicMock()
    client.acquisition.get_tile = AsyncMock(return_value=SimpleNamespace(
        image=None if new_image else location(REMOTE_SERVER if remote else LOCAL_SERVER)
    ))
    client.acquisition.get = AsyncMock(return_value=SimpleNamespace(dataset_id="dataset"))
    error = TEMdbServerError("remote request failed", 503)
    resource = client.dataset if method == "dataset.get" else client.acquisition
    setattr(resource, method.split(".")[-1], AsyncMock(side_effect=error))
    monkeypatch.setattr(app_module.config, "s3_server", LOCAL_SERVER)
    monkeypatch.setattr(
        app_module, "image_storage_operation", AsyncMock(return_value="https://signed.example/image")
    )
    kwargs = {"acquisition_id": "acquisition", "tile_id": "tile", "client": client, "s3": MagicMock()}
    if handler_name == "tile_image_get_url":
        kwargs["expiration"] = 60
    elif handler_name == "tile_image_put_url":
        kwargs["storage_location"] = FileObjectRequest(key="new.tif") if new_image else None

    with pytest.raises(HTTPException) as caught:
        asyncio.run(getattr(app_module, handler_name)(**kwargs))
    assert caught.value.status_code == 503
    assert caught.value.detail == "remote request failed"
    assert caught.value.__cause__ is error


@pytest.fixture(params=["section", "tile"])
def image_api(request, monkeypatch):
    from temdb_proxy import app as app_module

    kind = request.param
    client = SimpleNamespace(
        section=SimpleNamespace(
            get=AsyncMock(),
            get_image_url=AsyncMock(),
            put_image_url=AsyncMock(),
            delete_image=AsyncMock(),
            update=AsyncMock(),
        ),
        acquisition=SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(dataset_id="dataset")),
            get_tile=AsyncMock(),
            get_image_url=AsyncMock(),
            put_image_url=AsyncMock(),
            delete_image=AsyncMock(),
            update_tile=AsyncMock(),
        ),
        cutting_session=SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(block_id="block"))
        ),
        block=SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(default_storage=None))
        ),
        dataset=SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(default_storage=None))
        ),
    )
    resource = client.section if kind == "section" else client.acquisition
    get = resource.get if kind == "section" else resource.get_tile
    update = resource.update if kind == "section" else resource.update_tile
    field = "optical_image" if kind == "section" else "image"
    ids = ("section",) if kind == "section" else ("acquisition", "tile")
    path = (
        "/sections/section/image"
        if kind == "section"
        else "/acquisitions/acquisition/tiles/tile/image"
    )
    record = SimpleNamespace(**{field: None}, cutting_session_id="session")
    get.return_value = record
    storage = MagicMock()
    storage.generate_presigned_url.return_value = "https://signed.example/image"
    monkeypatch.setattr(app_module, "s3_client", lambda: storage)
    monkeypatch.setattr(app_module.config, "s3_server", LOCAL_SERVER)
    monkeypatch.setattr(app_module.config, "default_presigned_url_expiration", 3600)
    monkeypatch.setattr(app_module.config, "default_storage", None)
    app.dependency_overrides[get_temdb_client] = lambda: client
    try:
        with patch("temdb_proxy.app.TEMdbClient") as constructor:
            constructor.return_value.__aenter__ = AsyncMock(return_value=client)
            constructor.return_value.__aexit__ = AsyncMock(return_value=False)
            with TestClient(app) as http:
                yield SimpleNamespace(
                    http=http,
                    path=path,
                    client=client,
                    resource=resource,
                    get=get,
                    update=update,
                    field=field,
                    ids=ids,
                    record=record,
                    storage=storage,
                    defaults=client.block if kind == "section" else client.dataset,
                )
    finally:
        app.dependency_overrides.clear()


def location(server=LOCAL_SERVER):
    return FileObject(
        protocol="s3", server=server, bucket="images", key="folder/image.tif"
    )


def set_image(api, server=LOCAL_SERVER):
    image = location(server)
    setattr(api.record, api.field, image)
    return image


def test_local_download_uses_requested_expiration(image_api):
    api = image_api
    set_image(api)
    response = api.http.get(api.path, params={"expiration": 120})
    assert response.status_code == 200
    assert response.json()["expiration"] == 120
    api.storage.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={"Bucket": "images", "Key": "folder/image.tif"},
        ExpiresIn=120,
    )
    api.resource.get_image_url.assert_not_awaited()


def test_download_default_expiration(image_api):
    set_image(image_api)
    response = image_api.http.get(image_api.path)
    assert response.status_code == 200
    assert response.json()["expiration"] == 3600


def test_storage_client_reused_across_requests(image_api):
    api = image_api
    set_image(api)
    for _ in range(2):
        assert api.http.get(api.path).status_code == 200
    assert api.storage.generate_presigned_url.call_count == 2
    api.storage.close.assert_not_called()


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_missing_image(image_api, method):
    response = image_api.http.request(method, image_api.path)
    assert response.status_code == 404
    image_api.storage.generate_presigned_url.assert_not_called()
    image_api.storage.delete_object.assert_not_called()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_missing_record(image_api, method):
    image_api.get.return_value = None
    assert image_api.http.request(method, image_api.path).status_code == 404


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_upstream_errors_preserve_status(image_api, method):
    image_api.get.side_effect = TEMdbServerError("upstream unavailable", 503)
    response = image_api.http.request(method, image_api.path)
    assert response.status_code == 503
    assert response.json()["detail"] == "upstream unavailable"


@pytest.mark.parametrize(
    "method,attribute",
    [("GET", "get_image_url"), ("POST", "put_image_url"), ("DELETE", "delete_image")],
)
def test_remote_storage_delegation(image_api, method, attribute):
    api = image_api
    image = set_image(api, REMOTE_SERVER)
    delegated = FileObjectResponse(
        url="https://remote.example/signed", expiration=300, **image.model_dump()
    )
    getattr(api.resource, attribute).return_value = (
        None if method == "DELETE" else delegated
    )
    response = api.http.request(method, api.path)
    assert response.status_code == {"GET": 200, "POST": 201, "DELETE": 204}[method]
    if method == "GET":
        api.resource.get_image_url.assert_awaited_once_with(*api.ids, expiration=None)
    elif method == "DELETE":
        api.resource.delete_image.assert_awaited_once_with(*api.ids)
        assert response.content == b""
    else:
        api.resource.put_image_url.assert_awaited_once()
        forwarded = api.resource.put_image_url.await_args.args[-1]
        if api.field == "optical_image":
            assert forwarded is None
        else:
            assert forwarded.key == "/folder/image.tif"
    api.storage.generate_presigned_url.assert_not_called()
    api.storage.delete_object.assert_not_called()
    api.update.assert_not_awaited()


def test_local_delete_clears_metadata(image_api):
    api = image_api
    set_image(api)
    response = api.http.delete(api.path)
    assert response.status_code == 204
    assert response.content == b""
    api.storage.delete_object.assert_called_once_with(
        Bucket="images", Key="folder/image.tif"
    )
    api.update.assert_awaited_once_with(*api.ids, **{api.field: None})


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_storage_failure_does_not_update_metadata(image_api, method):
    api = image_api
    set_image(api)
    error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject"
    )
    api.storage.generate_presigned_url.side_effect = error
    api.storage.delete_object.side_effect = error
    response = api.http.request(method, api.path)
    assert response.status_code == 500
    api.update.assert_not_awaited()


def test_upload_requires_location_for_new_image(image_api):
    assert image_api.http.post(image_api.path).status_code == 400


def test_upload_existing_location_without_mutating_record(image_api):
    api = image_api
    original = set_image(api)
    before = original.model_dump()
    response = api.http.post(api.path)
    assert response.status_code == 201
    assert response.json()["key"] == "folder/image.tif"
    assert original.model_dump() == before
    api.update.assert_awaited_once_with(*api.ids, **{api.field: before})
    api.storage.generate_presigned_url.assert_called_once_with(
        "put_object",
        Params={"Bucket": "images", "Key": "folder/image.tif"},
        ExpiresIn=3600,
    )


def test_upload_applies_parent_defaults(image_api):
    api = image_api
    api.defaults.get.return_value.default_storage = StorageDefault(
        protocol="s3", server=LOCAL_SERVER, bucket="images", expiration=90
    )
    response = api.http.post(api.path, json={"key": "new.tif"})
    assert response.status_code == 201
    assert response.json()["expiration"] == 90
    assert response.json()["bucket"] == "images"
    api.update.assert_awaited_once_with(
        *api.ids,
        **{
            api.field: {
                "protocol": "s3",
                "server": LOCAL_SERVER,
                "bucket": "images",
                "key": "new.tif",
            }
        },
    )


def test_upload_cannot_change_existing_location(image_api):
    api = image_api
    set_image(api)
    response = api.http.post(
        api.path,
        json={
            "protocol": "s3",
            "server": LOCAL_SERVER,
            "bucket": "images",
            "key": "/different.tif",
        },
    )
    assert response.status_code == 400
    api.update.assert_not_awaited()
    api.storage.generate_presigned_url.assert_not_called()


@pytest.mark.parametrize("expiration", [0, -1])
def test_invalid_download_expiration(image_api, expiration):
    assert (
        image_api.http.get(
            image_api.path, params={"expiration": expiration}
        ).status_code
        == 422
    )


def test_upload_metadata_update_failure(image_api):
    api = image_api
    set_image(api)
    api.update.side_effect = TEMdbServerError("write conflict", 409)
    assert api.http.post(api.path).status_code == 409


def test_missing_storage_credentials(image_api):
    api = image_api
    set_image(api)
    api.storage.generate_presigned_url.side_effect = NoCredentialsError()
    assert api.http.get(api.path).status_code == 500


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_local_unsupported_protocol(image_api, method):
    api = image_api
    image = location()
    image.protocol = StorageProtocol.GCS
    setattr(api.record, api.field, image)
    assert api.http.request(method, api.path).status_code == 501
    api.update.assert_not_awaited()


def test_missing_storage_defaults_parent(image_api):
    image_api.defaults.get.return_value = None
    response = image_api.http.post(image_api.path, json={"key": "new.tif"})
    assert response.status_code == 404
    image_api.update.assert_not_awaited()


def test_global_storage_defaults(image_api, monkeypatch):
    from temdb_proxy.app import config

    monkeypatch.setattr(
        config,
        "default_storage",
        StorageDefault(
            protocol="s3", server=LOCAL_SERVER, bucket="global-images", expiration=60
        ),
    )
    response = image_api.http.post(image_api.path, json={"key": "new.tif"})
    assert response.status_code == 201
    assert response.json()["bucket"] == "global-images"
    assert response.json()["expiration"] == 60


@pytest.mark.parametrize("expiration", [0, -1])
def test_invalid_upload_expiration(image_api, expiration):
    set_image(image_api)
    response = image_api.http.post(
        image_api.path,
        json={
            "protocol": "s3",
            "server": LOCAL_SERVER,
            "bucket": "images",
            "key": "/folder/image.tif",
            "expiration": expiration,
        },
    )
    assert response.status_code == 422
    image_api.update.assert_not_awaited()


def test_remote_error_propagated(image_api):
    set_image(image_api, REMOTE_SERVER)
    image_api.resource.get_image_url.side_effect = TEMdbServerError(
        "permission denied", 403
    )
    response = image_api.http.get(image_api.path)
    assert response.status_code == 403
    assert response.json()["detail"] == "permission denied"


def test_delete_metadata_error_propagated(image_api):
    set_image(image_api)
    image_api.update.side_effect = TEMdbServerError("update failed", 500)
    assert image_api.http.delete(image_api.path).status_code == 500
