import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

from temdb_proxy.app import app, get_temdb_client


class ClientLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_is_shared_and_closed_on_shutdown(self) -> None:
        with patch("temdb_proxy.app.TEMdbClient") as constructor:
            client = constructor.return_value
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)

            async with app.router.lifespan_context(app) as state:
                first = Request({"type": "http", "state": state.copy()})
                second = Request({"type": "http", "state": state.copy()})
                self.assertIs(get_temdb_client(first), client)
                self.assertIs(get_temdb_client(second), client)
                constructor.assert_called_once()
                client.__aexit__.assert_not_awaited()

            client.__aexit__.assert_awaited_once()

    async def test_client_is_closed_when_lifespan_exits_with_error(self) -> None:
        with patch("temdb_proxy.app.TEMdbClient") as constructor:
            client = constructor.return_value
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)

            with self.assertRaisesRegex(RuntimeError, "test failure"):
                async with app.router.lifespan_context(app):
                    raise RuntimeError("test failure")

            client.__aexit__.assert_awaited_once()
