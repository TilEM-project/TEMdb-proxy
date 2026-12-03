from contextlib import asynccontextmanager
from contextvars import ContextVar

from httpx import AsyncBaseTransport
from temdb.client import TEMdbClient, TEMdbServerError
from fastapi import HTTPException


class TEMdbUseKeyClient(TEMdbClient):
    def __init__(
        self,
        base_url: str,
        api_version: str = "v2",
        api_key: str | None = None,
        timeout: float = 30,
        debug: bool = False,
        transport: AsyncBaseTransport | None = None,
    ):
        super().__init__(
            base_url,
            api_version=api_version,
            api_key=api_key,
            timeout=timeout,
            debug=debug,
            transport=transport,
        )
        self._headers: ContextVar[dict[str, str]] = ContextVar(
            "temdb_client_headers", default={}
        )

    async def __aenter__(self):
        return self

    @asynccontextmanager
    async def use_headers(self, headers: dict[str, str]):
        token = self._headers.set({**self._headers.get(), **headers})
        try:
            yield
        finally:
            self._headers.reset(token)

    @asynccontextmanager
    async def use_api_key(self, api_key: str):
        async with self.use_headers({"Authorization": f"Bearer {api_key}", "X-API-Key": api_key}):
            yield

    async def _api_request(self, method: str, endpoint: str, **kwargs):
        headers = self._headers.get().copy()
        headers.update(kwargs.pop("headers", {}))
        try:
            return await super()._api_request(method, endpoint, headers=headers, **kwargs)
        except TEMdbServerError as e:
            raise HTTPException(status_code=e.code, detail=f"Error from {self.raw_base_url}: {e}") from e
