import asyncio
import unittest

import httpx

from temdb_proxy.client import TEMdbUseKeyClient


class TEMdbUseKeyClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[httpx.Request] = []

        def handle_request(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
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
