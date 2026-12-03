import asyncio
import importlib.metadata
import unittest

import httpx

from temdb_proxy.client import TEMdbUseKeyClient


class TEMdbUseKeyClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[httpx.Request] = []

        def handle_request(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path.endswith("/contract"):
                return httpx.Response(
                    200,
                    json={
                        "api": "v2",
                        "server_version": "4.0.0",
                        "models_version": importlib.metadata.version("temdb-models"),
                    },
                )
            return httpx.Response(200, json={})

        self.client = TEMdbUseKeyClient(
            "https://temdb.example",
            transport=httpx.MockTransport(handle_request),
        )
        self.client.contract = {}

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_concurrent_api_key_contexts_are_isolated(self) -> None:
        both_entered = asyncio.Event()
        entered = 0

        async def make_request(api_key: str) -> None:
            nonlocal entered
            async with self.client.use_api_key(api_key):
                entered += 1
                if entered == 2:
                    both_entered.set()
                await both_entered.wait()
                await self.client._api_request("GET", "/resource")

        await asyncio.gather(make_request("key-a"), make_request("key-b"))

        self.assertCountEqual(
            [request.headers["authorization"] for request in self.requests],
            ["Bearer key-a", "Bearer key-b"],
        )
        self.assertCountEqual(
            [request.headers["x-api-key"] for request in self.requests],
            ["key-a", "key-b"],
        )

    async def test_lazy_contract_check_uses_request_api_key(self) -> None:
        self.client.contract = None

        async with self.client.use_api_key("request-key"):
            await self.client._api_request("GET", "/resource")

        contract_request, resource_request = self.requests
        self.assertEqual(contract_request.url.path, "/api/v2/contract")
        self.assertEqual(contract_request.headers["x-api-key"], "request-key")
        self.assertEqual(resource_request.headers["x-api-key"], "request-key")

    async def test_nested_header_context_restores_outer_headers(self) -> None:
        async with self.client.use_headers({"X-Request-ID": "outer"}):
            async with self.client.use_api_key("nested-key"):
                await self.client._api_request("GET", "/nested")
            await self.client._api_request("GET", "/outer")

        nested, outer = self.requests
        self.assertEqual(nested.headers["authorization"], "Bearer nested-key")
        self.assertEqual(nested.headers["x-request-id"], "outer")
        self.assertNotIn("authorization", outer.headers)
        self.assertEqual(outer.headers["x-request-id"], "outer")
