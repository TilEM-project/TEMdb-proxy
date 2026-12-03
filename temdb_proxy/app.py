from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import wraps
from inspect import Parameter, signature
from logging import getLogger
from typing import Annotated, Any, TypedDict
import importlib.metadata

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status, Header
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from temdb.client import TEMdbServerError, TEMdbContractError
from temdb.models import (
    FileObject,
    FileObjectRequest,
    FileObjectResponse,
    StorageProtocol,
    SectionImage,
    acquisition,
    Contract,
)
from temdb.server.storage import StorageClientManager

from temdb_proxy.client import TEMdbUseKeyClient
from temdb_proxy.config import config

logger = getLogger(__name__)


class AppState(TypedDict):
    temdb_client: TEMdbUseKeyClient
    storage_client_manager: StorageClientManager


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[AppState]:
    storage_client_manager = StorageClientManager()
    try:
        async with TEMdbUseKeyClient(base_url=config.base_url) as client:
            yield {
                "temdb_client": client,
                "storage_client_manager": storage_client_manager,
            }
    finally:
        await run_in_threadpool(storage_client_manager.close)


def get_temdb_client(request: Request) -> TEMdbUseKeyClient:
    return request.state.temdb_client


TEMdbClientDependency = Annotated[TEMdbUseKeyClient, Depends(get_temdb_client)]


def get_storage_client_manager(request: Request) -> StorageClientManager:
    return request.state.storage_client_manager


StorageClientManagerDependency = Annotated[
    StorageClientManager, Depends(get_storage_client_manager)
]

app = FastAPI(title="TEMdb Proxy", version="0.0.0", lifespan=lifespan)


@app.exception_handler(TEMdbServerError)
async def handle_temdb_error(request: Request, error: TEMdbServerError) -> JSONResponse:
    return JSONResponse(status_code=error.code, content={"detail": str(error)})


def use_api_key(func):
    original_signature = signature(func)
    parameters = [
        parameter
        for parameter in original_signature.parameters.values()
        if parameter.name not in {"authorization", "x_api_key"}
    ]
    parameters.extend(
        [
            Parameter(
                "authorization",
                Parameter.KEYWORD_ONLY,
                default=None,
                annotation=Annotated[str | None, Header()],
            ),
            Parameter(
                "x_api_key",
                Parameter.KEYWORD_ONLY,
                default=None,
                annotation=Annotated[str | None, Header()],
            ),
        ]
    )

    @wraps(func)
    async def wrapper(*args, **kwargs):
        headers = {}
        authorization = kwargs.pop("authorization", None)
        x_api_key = kwargs.pop("x_api_key", None)
        if authorization is not None:
            headers["Authorization"] = authorization
        if x_api_key is not None:
            headers["X-API-Key"] = x_api_key
        async with kwargs["client"].use_headers(headers):
            return await func(*args, **kwargs)

    wrapper.__signature__ = original_signature.replace(parameters=parameters)
    return wrapper


@app.get("/sections/{section_id}/images/{name}")
@use_api_key
async def section_image_get_url(
    section_id: str,
    name: SectionImage,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
    expiration: int | None = Query(
        None, gt=0, description="expiration time in seconds for the presigned URL"
    ),
) -> FileObjectResponse:
    """
    Get the image for a specific section.

    Args:
        section_id (str): The ID of the section.
        name (SectionImage): The name of the image.
    """
    section = await client.section.get(section_id)
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    stored = getattr(section.optical_images or {}, name.value, None)
    if stored is None:
        raise HTTPException(
            status_code=404,
            detail=f"Section '{section_id}' does not have an image named '{name.value}'",
        )
    if stored.server != config.s3_server:
        return await client.section.get_image_url(section_id, name, expiration=expiration)
    if stored.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    expiration = (
        expiration
        if expiration is not None
        else config.default_presigned_url_expiration
    )
    return await storage_client_manager.get_url(stored, expiration)


@app.delete("/sections/{section_id}/images/{name}", status_code=204)
@use_api_key
async def delete_section_image(
    section_id: str,
    name: SectionImage,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
) -> None:
    """
    Delete the image for a specific section.

    Args:
        section_id (str): The ID of the section.
        name (SectionImage): The name of the image.
    """
    section = await client.section.get(section_id)
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    stored = getattr(section.optical_images or {}, name.value, None)
    if stored is None:
        raise HTTPException(
            status_code=404,
            detail=f"Section '{section_id}' does not have an image named '{name.value}'",
        )
    if stored.server != config.s3_server:
        return await client.section.delete_image(section_id, name)
    if stored.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    await storage_client_manager.delete(stored)
    optical_images = (
        section.optical_images.model_dump() if section.optical_images is not None else {}
    )
    optical_images[name.value] = None
    try:
        await client.section.update(section_id, optical_images=optical_images)
    except TEMdbServerError as e:
        logger.error(
            f"Failed to update section '{section_id}' after deleting image '{name.value}': {e}"
        )
        raise HTTPException(status_code=e.code, detail=str(e)) from e


@app.post("/sections/{section_id}/images/{name}", status_code=201)
@use_api_key
async def section_image_put_url(
    section_id: str,
    name: SectionImage,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
    storage_location: FileObjectRequest = Body(
        ..., description="Storage location details for the image"
    ),
) -> FileObjectResponse:
    """
    Get a presigned URL for uploading an image for a specific section.

    Args:
        section_id (str): The ID of the section.
        name (SectionImage): The name of the image.
        storage_location (FileObjectRequest): The storage_location body containing the file object details.
    """
    orig_request = storage_location.model_copy(deep=True) if storage_location else None
    section = await client.section.get(section_id)
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    stored = getattr(section.optical_images, name.value, None)
    if not storage_location.complete:
        block = await client.block.get(section.specimen_id, section.block_id)
        if not block:
            raise HTTPException(
                status_code=404,
                detail=f"Block '{section.block_id}' not found for section '{section_id}'",
            )
        if block.default_storage is not None:
            storage_location = storage_location.apply_defaults(block.default_storage)
    if not storage_location.complete and config.default_storage is not None:
        storage_location = storage_location.apply_defaults(config.default_storage)

    storage_client_manager.finalize(storage_location)

    if stored is not None and storage_location != stored:
        raise HTTPException(
            status_code=400,
            detail=f"Section '{section_id}' already has an image named '{name.value}' with a different storage location. Delete the existing image before uploading a new one.",
        )

    if storage_location.server != config.s3_server:
        return await client.section.put_image_url(
            section_id, name, orig_request
        )
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )

    response = await storage_client_manager.put_url(storage_location)

    if storage_location != stored:
        optical_images = (
            section.optical_images.model_dump() if section.optical_images is not None else {}
        )
        optical_images[name.value] = storage_location.model_dump(include=set(FileObject.model_fields))
        try:
            await client.section.update(section_id, optical_images=optical_images)
        except HTTPException as e:
            logger.error(
                f"Failed to update section '{section_id}' with new image '{name.value}': {e}"
            )
            raise HTTPException(status_code=e.code, detail=f"Failed to update section'{section_id}' with new image '{name.value}': {e}") from e

    return response


@app.post("/acquisitions/{acquisition_id}/tiles/images", response_model=dict[str, Any])
@use_api_key
async def tile_image_put_urls(
    acquisition_id: str,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
    expiration: int | None = Query(3600, description="Expiration time in seconds for the presigned URL"),
    cursor: str | None = Query(None, description="next_cursor of the previous page"),
    limit = Query(100, ge=1, le=1000),
    image_hashes: dict[str, str] = Body(..., description="A mapping of tile ids to hashes"),
):
    """Generate presigned PUT URLs for the tiles in an acquisition."""
    tiles = await client.acquisition.get_tiles(acquisition_id, cursor=cursor, limit=limit)
    if not tiles:
        raise HTTPException(status_code=404, detail=f"No tiles found for acquisition '{acquisition_id}'")

    urls = {}
    errors = {}

    remote_hashes = {}

    for tile in tiles:
        if tile.image is None:
            continue
        hash = image_hashes.get(tile.tile_id)
        if hash is None:
            raise HTTPException(500, f"Tile '{tile.tile_id}' is missing a hash in the request body")
        storage_location = FileObjectRequest.from_tile_object(tile.image, hash, expiration)
        storage_client_manager.finalize(storage_location)
        if storage_location.server != config.s3_server:
            remote_hashes[tile.tile_id] = hash
            continue
        if storage_location.protocol != StorageProtocol.S3:
            errors[tile.tile_id] = "Only S3 storage protocol is supported locally"
            continue
        try:
            urls[tile.tile_id] = await storage_client_manager.put_url(storage_location)
        except HTTPException as e:
            logger.error(f"Error generating presigned URL for tile {tile_id}: {e.detail}")
            errors[tile.tile_id] = e.detail

    if remote_hashes:
        remote_urls = await client.acquisition.put_image_urls(acquisition_id, remote_hashes, limit=limit)
        assert remote_urls.next_cursor is None
        urls.update(remote_urls.urls)
        errors.update(remote_urls.errors)

    return {
        "urls": urls,
        "errors": errors,
        "next_cursor": tiles.next_cursor,
    }


@app.get("/acquisitions/{acquisition_id}/tiles/images", response_model=dict[str, Any])
@use_api_key
async def tile_image_get_urls(
        acquisition_id: str,
        client: TEMdbClientDependency,
        storage_client_manager: StorageClientManagerDependency,
        expiration: int | None = Query(3600, description="Expiration time in seconds for the presigned URL"),
        cursor: str | None = Query(None, description="next_cursor of the previous page"),
        limit = Query(100, ge=1, le=1000),
):
    """Generate presigned GET URLs for the tiles in an acquisition."""
    tiles = await client.acquisition.get_tiles(acquisition_id, cursor=cursor, limit=limit)
    if not tiles:
        raise HTTPException(status_code=404, detail=f"No tiles found for acquisition '{acquisition_id}'")

    urls = {}
    errors = {}

    remote_tile_ids = []

    for tile in tiles:
        if tile.image is None:
            continue
        storage_location = tile.image
        if storage_location.server != config.s3_server:
            remote_tile_ids.append(tile.tile_id)
            continue
        if storage_location.protocol != StorageProtocol.S3:
            errors[tile.tile_id] = "Only S3 storage protocol is supported locally"
            continue
        try:
            urls[tile.tile_id] = await storage_client_manager.get_url(storage_location, expiration)
        except HTTPException as e:
            logger.error(f"Error generating presigned URL for tile {tile.tile_id}: {e.detail}")
            errors[tile.tile_id] = e.detail

    if remote_tile_ids:
        remote_urls = await client.acquisition.get_image_urls(acquisition_id, remote_tile_ids, limit=limit)
        assert remote_urls.next_cursor is None
        urls.update(remote_urls.urls)
        errors.update(remote_urls.errors)

    return {
        "urls": urls,
        "errors": errors,
        "next_cursor": tiles.next_cursor,
    }


@app.post("/acquisitions/{acquisition_id}/tiles/images/urls", response_model=dict[str, Any])
@use_api_key
async def selective_tile_image_get_urls(
        acquisition_id: str,
        client: TEMdbClientDependency,
        storage_client_manager: StorageClientManagerDependency,
        expiration: int | None = Query(3600, description="Expiration time in seconds for the presigned URL"),
        cursor: str | None = Query(None, description="next_cursor of the previous page"),
        limit = Query(100, ge=1, le=1000),
        tile_ids: list[str] = Body(..., description="List of tile ids to generate presigned GET URLs for"),
):
    """Generate presigned GET URLS for the listed tiles in an acquisition."""
    tiles = await client.acquisition.get_tiles(acquisition_id, cursor=cursor, limit=limit, tile_ids=tile_ids)
    if not tiles:
        raise HTTPException(status_code=404, detail=f"No tiles found for acquisition '{acquisition_id}'")

    urls = {}
    errors = {}

    remote_tile_ids = []

    for tile in tiles:
        if tile.tile_id not in tile_ids:
            continue
        if tile.image is None:
            continue
        storage_location = tile.image
        if storage_location.server != config.s3_server:
            remote_tile_ids.append(tile.tile_id)
            continue
        if storage_location.protocol != StorageProtocol.S3:
            errors[tile.tile_id] = "Only S3 storage protocol is supported locally"
            continue
        try:
            urls[tile.tile_id] = await storage_client_manager.get_url(storage_location, expiration)
        except HTTPException as e:
            logger.error(f"Error generating presigned URL for tile {tile.tile_id}: {e.detail}")
            errors[tile.tile_id] = e.detail

    if remote_tile_ids:
        remote_urls = await client.acquisition.get_image_urls(acquisition_id, remote_tile_ids, limit=limit)
        assert remote_urls.next_cursor is None
        urls.update(remote_urls.urls)
        errors.update(remote_urls.errors)

    return {
        "urls": urls,
        "errors": errors,
        "next_cursor": tiles.next_cursor,
    }


@app.delete('/acquisitions/{acquisition_id}/tiles/images', response_model=dict[str, Any])
@use_api_key
async def delete_tile_images(
        acquisition_id: str,
        client: TEMdbClientDependency,
        storage_client_manager: StorageClientManagerDependency,
        tile_ids: list[str] = Body(..., description="List of tile ids to delete images for"),
        cursor: str | None = Query(None, description="next_cursor of the previous page"),
        limit = Query(100, ge=1, le=1000),
):
    """Delete images for the listed tiles in an acquisition."""
    tiles = await client.acquisition.get_tiles(acquisition_id, tile_ids=tile_ids)
    if not tiles:
        raise HTTPException(status_code=404, detail=f"No tiles found for acquisition '{acquisition_id}'")

    deleted = []
    errors = {}

    remote_delete = []

    for tile in tiles:
        if tile.tile_id not in tile_ids:
            continue
        if tile.image is None:
            continue
        storage_location = tile.image
        if storage_location.server != config.s3_server:
            remote_delete.append(tile.tile_id)
        if storage_location.protocol != StorageProtocol.S3:
            errors[tile.tile_id] = "Only S3 storage protocol is supported locally"
            continue
        try:
            await storage_client_manager.delete(storage_location)
            deleted.append(tile.tile_id)
        except Exception as e:
            logger.error(f"Error deleting image for tile {tile.tile_id}: {e}")
            errors[tile.tile_id] = str(e)

    tile_update_response = await client.acquisition.update_tiles_bulk(
        acquisition_id,
        {tile_id: TileUpdate(image=None) for tile_id in deleted},
    )

    for tile in tile_update_response:
        if tile.image is not None:
            raise HTTPException(500, f"Failed to update tile '{tile.tile_id}' after deleting image")

    if remote_delete:
        try:
            delete_response = await client.acquisition.delete_images(acquisition_id, remote_delete)
            assert delete_response.next_cursor is None
            deleted.extend(delete_response.delete_images)
            errors.update(delete_response.errors)
        except TEMdbServerError as e:
            logger.error(f"Error deleting remote images for tiles {remote_delete}: {e}")
            for tile_id in remote_delete:
                errors[tile_id] = str(e)

    return {
        "delete_images": deleted,
        "errors": errors,
        "next_cursor": tiles.next_cursor,
    }
    

@app.post("/acquisitions/{acquisition_id}/tiles/{tile_id}/image", response_model=FileObjectResponse)
@use_api_key
async def tile_image_put_url(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
    storage_location: FileObjectRequest = Body(
        ..., description="Storage location details for the image"
    ),
):
    """Generate a presigned PUT URL for a specific tile in an acquisition."""
    orig_request = storage_location.model_copy(deep=True) if storage_location else None
    tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    if not tile:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found in acquisition '{acquisition_id}'")
    if not storage_location.complete and tile.image is not None:
        storage_location = storage_client_manager.apply_file_object(storage_location, tile.image)

    if not storage_location.complete:
        acquisition = await client.acquisition.get(acquisition_id)
        if not acquisition:
            raise HTTPException(status_code=404, detail=f"Acquisition '{acquisition_id}' not found")
        dataset = await client.dataset.get(acquisition.dataset_id)
        if not dataset:
            raise HTTPException(status_code=404, detail=f"Dataset '{acquisition.dataset_id}' not found")
        if dataset.default_storage is not None:
            storage_location = storage_location.apply_defaults(dataset.default_storage)

    if not storage_location.complete and config.default_storage is not None:
        storage_location = storage_location.apply_defaults(config.default_storage)

    storage_client_manager.finalize(storage_location)

    if tile.image is not None and storage_location != tile.image:
        raise HTTPException(
            status_code=400,
            detail=f"Tile '{tile_id}' already has an image with a different storage location. Delete the existing image before uploading a new one.",
        )

    if storage_location.server != config.s3_server:
        return await client.acquisition.put_image_url(acquisition_id, tile_id, orig_request)

    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )

    response = await storage_client_manager.put_url(storage_location)

    if storage_location != tile.image:
        await client.acquisition.update_tile(acquisition_id, tile_id, image=storage_location)

    return response


@app.get("/acquisitions/{acquisition_id}/tiles/{tile_id}/image", response_model=FileObjectResponse)
@use_api_key
async def tile_image_get_url(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
    expiration: int | None = Query(
        3600, description="Expiration time in seconds for the presigned URL"
    ),
):
    """Generate a presigned GET URL for a specific tile in an acquisition."""
    tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    if not tile:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found in acquisition '{acquisition_id}'")
    if tile.image is None:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' does not have an image")

    storage_location = tile.image

    if storage_location.server != config.s3_server:
        return await client.acquisition.get_image_url(acquisition_id, tile_id, expiration=expiration)

    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )

    return await storage_client_manager.get_url(storage_location, expiration)


@app.delete("/acquisitions/{acquisition_id}/tiles/{tile_id}/image", status_code=204)
@use_api_key
async def tile_image_delete(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    storage_client_manager: StorageClientManagerDependency,
):
    """Delete the image for a specific tile in an acquisition."""
    tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    if not tile:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found in acquisition '{acquisition_id}'")
    if tile.image is None:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' does not have an image")

    storage_location = tile.image

    if storage_location.server != config.s3_server:
        return await client.acquisition.delete_image(acquisition_id, tile_id)

    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )

    await storage_client_manager.delete(storage_location)
    await client.acquisition.update_tile(acquisition_id, tile_id, image=None)


@app.get("/contract", response_model=Contract)
@use_api_key
async def contract(client: TEMdbClientDependency):
    try:
        contract = await client.check_contract()
    except TEMdbContractError as e:
        raise HTTPException(500, f"Contract check failed between TEMdbProxy and remote TEMdb server: {e}")
    return {
        "api": "v2",
        "server_version": contract["server_version"],
        "models_version": contract["models_version"],
        # "proxy_server_version": app.version,
        # "proxy_model_version": importlib.metadata.version("temdb-models"),
    }


@app.get("/health")
@use_api_key
async def health(client: TEMdbClientDependency):
    """Health check endpoint to verify connectivity with the TEMdb server."""
    try:
        health = await client.health_check()
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=f"Error from {client.raw_base_url}: {e}") from e
    health["proxy_status"] = "ok"
    return health
