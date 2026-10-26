import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging import getLogger
from typing import Annotated, TypedDict

from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from temdb.client import TEMdbClient, TEMdbServerError
from temdb.models import (
    FileObject,
    FileObjectRequest,
    FileObjectResponse,
    StorageProtocol,
)

from temdb_proxy import storage
from temdb_proxy.storage import config, s3_client

logger = getLogger(__name__)


class AppState(TypedDict):
    temdb_client: TEMdbClient
    s3_client: BaseClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[AppState]:
    async with TEMdbClient(
        base_url=os.environ.get("TEMDB_BASE_URL", "https://temdb.tilem.org"),
    ) as client:
        storage_client = await run_in_threadpool(s3_client)
        try:
            yield {"temdb_client": client, "s3_client": storage_client}
        finally:
            await run_in_threadpool(storage_client.close)


def get_temdb_client(request: Request) -> TEMdbClient:
    return request.state.temdb_client


TEMdbClientDependency = Annotated[TEMdbClient, Depends(get_temdb_client)]


def get_s3_client(request: Request) -> BaseClient:
    return request.state.s3_client


S3ClientDependency = Annotated[BaseClient, Depends(get_s3_client)]

app = FastAPI(title="TEMdb Proxy", version="0.1.0", lifespan=lifespan)


async def image_storage_operation(
    client: BaseClient,
    operation: str,
    location: FileObject | FileObjectRequest,
    expiration: int | None = None,
) -> str | None:
    def execute() -> str | None:
        if operation == "delete_object":
            client.delete_object(Bucket=location.bucket, Key=location.key)
            return None
        return client.generate_presigned_url(
            operation,
            Params={"Bucket": location.bucket, "Key": location.key},
            ExpiresIn=expiration,
        )

    return await run_in_threadpool(execute)


@app.exception_handler(TEMdbServerError)
async def handle_temdb_error(request: Request, error: TEMdbServerError) -> JSONResponse:
    return JSONResponse(status_code=error.code, content={"detail": str(error)})


@app.get("/sections/{section_id}/image")
async def section_image_get_url(
    section_id: str,
    client: TEMdbClientDependency,
    s3: S3ClientDependency,
    expiration: int | None = Query(
        None, gt=0, description="expiration time in seconds for the presigned URL"
    ),
) -> FileObjectResponse:
    """
    Get the image for a specific section.

    Args:
        section_id (str): The ID of the section.
    """
    try:
        section = await client.section.get(section_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    storage_location = section.optical_image
    if not storage_location:
        raise HTTPException(
            status_code=404, detail=f"Section '{section_id}' does not have an image"
        )
    if storage_location.server != config.s3_server:
        try:
            return await client.section.get_image_url(section_id, expiration=expiration)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    expiration = (
        expiration
        if expiration is not None
        else config.default_presigned_url_expiration
    )
    try:
        presigned_url = await image_storage_operation(
            s3, "get_object", storage_location, expiration
        )
    except (BotoCoreError, ClientError) as e:
        logger.error(
            f"Failed to generate presigned URL for section '{section_id}': {e}"
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate presigned URL for section '{section_id}'",
        )
    return FileObjectResponse(
        url=presigned_url,
        expiration=expiration,
        **storage_location.model_dump(),
    )


@app.delete("/sections/{section_id}/image", status_code=204)
async def delete_section_image(
    section_id: str, client: TEMdbClientDependency, s3: S3ClientDependency
) -> None:
    """
    Delete the image for a specific section.

    Args:
        section_id (str): The ID of the section.
    """
    try:
        section = await client.section.get(section_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    storage_location = section.optical_image
    if not storage_location:
        raise HTTPException(
            status_code=404, detail=f"Section '{section_id}' does not have an image"
        )
    if storage_location.server != config.s3_server:
        try:
            return await client.section.delete_image(section_id)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    try:
        await image_storage_operation(s3, "delete_object", storage_location)
    except (BotoCoreError, ClientError) as e:
        logger.error(f"Failed to delete image for section '{section_id}': {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to delete image for section '{section_id}'"
        )
    try:
        await client.section.update(section_id, optical_image=None)
    except TEMdbServerError as e:
        logger.error(
            f"Failed to update section '{section_id}' after deleting image: {e}"
        )
        raise HTTPException(status_code=e.code, detail=str(e)) from e


@app.post("/sections/{section_id}/image", status_code=201)
async def section_image_put_url(
    section_id: str,
    client: TEMdbClientDependency,
    s3: S3ClientDependency,
    storage_location: FileObjectRequest | None = Body(
        None, description="Storage location details for the image"
    ),
) -> FileObjectResponse:
    """
    Get a presigned URL for uploading an image for a specific section.

    Args:
        section_id (str): The ID of the section.
        storage_location (FileObjectRequest): The storage_location body containing the file object details.
    """
    orig_request = storage_location.model_copy(deep=True) if storage_location else None
    try:
        section = await client.section.get(section_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if not section:
        raise HTTPException(status_code=404, detail=f"Section '{section_id}' not found")
    if storage_location is None and section.optical_image is None:
        raise HTTPException(
            status_code=400,
            detail="Storage location must be provided if the section does not already have one configured",
        )
    if storage_location is None:
        storage_location = FileObjectRequest(
            **{
                **section.optical_image.model_dump(),
                "key": "/" + section.optical_image.key.lstrip("/"),
            }
        )
    else:
        storage_location = storage_location.model_copy(deep=True)
    if section.optical_image is None and any(
        val is None
        for key, val in storage_location.model_dump().items()
        if key != "server"
    ):
        try:
            cutting_session = await client.cutting_session.get(
                section.cutting_session_id
            )
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
        if not cutting_session:
            raise HTTPException(
                status_code=404,
                detail=f"Cutting session '{section.cutting_session_id}' not found",
            )
        try:
            block = await client.block.get(cutting_session.block_id)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
        if not block:
            raise HTTPException(
                status_code=404, detail=f"Block '{cutting_session.block_id}' not found"
            )
        if block.default_storage is not None:
            storage_location = storage_location.apply_defaults(block.default_storage)
        if config.default_storage is not None:
            storage_location = storage_location.apply_defaults(config.default_storage)
    storage_location.key = storage_location.key.lstrip("/")
    if (
        section.optical_image is not None
        and storage_location.model_dump(exclude={"expiration"})
        != section.optical_image.model_dump()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Delete the existing image for section '{section_id}' before uploading a new one.",
        )
    if storage_location and storage_location.server != config.s3_server:
        try:
            return await client.section.put_image_url(
                section_id,
                orig_request,
            )
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    if storage_location.bucket is None:
        raise HTTPException(status_code=400, detail="Storage bucket must be configured")
    if storage_location.expiration is not None and storage_location.expiration <= 0:
        raise HTTPException(status_code=422, detail="Expiration must be positive")
    storage_location.expiration = (
        storage_location.expiration or config.default_presigned_url_expiration
    )
    try:
        presigned_url = await image_storage_operation(
            s3, "put_object", storage_location, storage_location.expiration
        )
    except (BotoCoreError, ClientError) as e:
        logger.error(
            f"Failed to generate presigned URL for section '{section_id}': {e}"
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate presigned URL for section '{section_id}'",
        )
    try:
        await client.section.update(
            section_id,
            optical_image=storage_location.model_dump(exclude={"expiration"}),
        )
    except TEMdbServerError as e:
        logger.error(
            f"Failed to update section '{section_id}' with new image location: {e}"
        )
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    return FileObjectResponse(
        url=presigned_url,
        **storage_location.model_dump(),
    )


@app.get("/acquisitions/{acquisition_id}/tiles/{tile_id}/image")
async def tile_image_get_url(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    s3: S3ClientDependency,
    expiration: int | None = Query(
        None, gt=0, description="Expiration time in seconds"
    ),
) -> FileObjectResponse:
    try:
        tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if tile is None:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found")
    storage_location = tile.image
    if storage_location is None:
        raise HTTPException(
            status_code=404, detail=f"Tile '{tile_id}' does not have an image"
        )
    if storage_location.server != config.s3_server:
        try:
            return await client.acquisition.get_image_url(
                acquisition_id, tile_id, expiration=expiration
            )
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    expiration = (
        expiration
        if expiration is not None
        else config.default_presigned_url_expiration
    )
    try:
        url = await image_storage_operation(
            s3, "get_object", storage_location, expiration
        )
    except (BotoCoreError, ClientError) as error:
        logger.exception("Failed to generate presigned URL for tile '%s'", tile_id)
        raise HTTPException(
            status_code=500, detail="Failed to generate presigned URL"
        ) from error
    return FileObjectResponse(
        url=url, expiration=expiration, **storage_location.model_dump()
    )


@app.delete("/acquisitions/{acquisition_id}/tiles/{tile_id}/image", status_code=204)
async def delete_tile_image(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    s3: S3ClientDependency,
) -> None:
    try:
        tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if tile is None:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found")
    storage_location = tile.image
    if storage_location is None:
        raise HTTPException(
            status_code=404, detail=f"Tile '{tile_id}' does not have an image"
        )
    if storage_location.server != config.s3_server:
        try:
            await client.acquisition.delete_image(acquisition_id, tile_id)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
        return
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    try:
        await image_storage_operation(s3, "delete_object", storage_location)
    except (BotoCoreError, ClientError) as error:
        logger.exception("Failed to delete image for tile '%s'", tile_id)
        raise HTTPException(status_code=500, detail="Failed to delete image") from error
    try:
        await client.acquisition.update_tile(acquisition_id, tile_id, image=None)
    except TEMdbServerError as e:
        logger.error(f"Failed to update tile '{tile_id}' after deleting image: {e}")
        raise HTTPException(status_code=e.code, detail=str(e)) from e


@app.post("/acquisitions/{acquisition_id}/tiles/{tile_id}/image", status_code=201)
async def tile_image_put_url(
    acquisition_id: str,
    tile_id: str,
    client: TEMdbClientDependency,
    s3: S3ClientDependency,
    storage_location: FileObjectRequest | None = Body(
        None, description="Storage location for the tile image"
    ),
) -> FileObjectResponse:
    orig_request = storage_location.model_copy(deep=True) if storage_location else None
    try:
        tile = await client.acquisition.get_tile(acquisition_id, tile_id)
    except TEMdbServerError as e:
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    if tile is None:
        raise HTTPException(status_code=404, detail=f"Tile '{tile_id}' not found")
    if storage_location is None and tile.image is None:
        raise HTTPException(status_code=400, detail="Storage location must be provided")
    if storage_location is None:
        storage_location = FileObjectRequest(
            **{**tile.image.model_dump(), "key": "/" + tile.image.key.lstrip("/")}
        )
    else:
        storage_location = storage_location.model_copy(deep=True)
    if tile.image is None and any(
        val is None
        for key, val in storage_location.model_dump().items()
        if key != "server"
    ):
        try:
            acquisition = await client.acquisition.get(acquisition_id)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
        if acquisition is None:
            raise HTTPException(
                status_code=404, detail=f"Acquisition '{acquisition_id}' not found"
            )
        if acquisition.dataset_id is None:
            raise HTTPException(status_code=400, detail="Acquisition has no dataset")
        try:
            dataset = await client.dataset.get(acquisition.dataset_id)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
        if dataset is None:
            raise HTTPException(
                status_code=404, detail=f"Dataset '{acquisition.dataset_id}' not found"
            )
        if dataset.default_storage is not None:
            storage_location = storage_location.apply_defaults(dataset.default_storage)
        if config.default_storage is not None:
            storage_location = storage_location.apply_defaults(config.default_storage)
    storage_location.key = storage_location.key.lstrip("/")
    if (
        tile.image is not None
        and storage_location.model_dump(exclude={"expiration"})
        != tile.image.model_dump()
    ):
        raise HTTPException(
            status_code=400,
            detail="Delete the existing image before changing its location",
        )
    if storage_location.server != config.s3_server:
        try:
            return await client.acquisition.put_image_url(
                acquisition_id,
                tile_id,
                orig_request,
            )
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=str(e)) from e
    if storage_location.protocol != StorageProtocol.S3:
        raise HTTPException(
            status_code=501, detail="Only S3 storage protocol is supported locally"
        )
    if storage_location.bucket is None:
        raise HTTPException(status_code=400, detail="Storage bucket must be configured")
    if storage_location.expiration is not None and storage_location.expiration <= 0:
        raise HTTPException(status_code=422, detail="Expiration must be positive")
    storage_location.expiration = (
        storage_location.expiration or config.default_presigned_url_expiration
    )
    try:
        url = await image_storage_operation(
            s3, "put_object", storage_location, storage_location.expiration
        )
    except (BotoCoreError, ClientError) as error:
        logger.exception("Failed to generate upload URL for tile '%s'", tile_id)
        raise HTTPException(
            status_code=500, detail="Failed to generate presigned URL"
        ) from error
    try:
        await client.acquisition.update_tile(
            acquisition_id,
            tile_id,
            image=storage_location.model_dump(exclude={"expiration"}),
        )
    except TEMdbServerError as e:
        logger.error(f"Failed to update tile '{tile_id}' with new image location: {e}")
        raise HTTPException(status_code=e.code, detail=str(e)) from e
    return FileObjectResponse(url=url, **storage_location.model_dump())
