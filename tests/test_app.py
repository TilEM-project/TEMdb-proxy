import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

from temdb_proxy.app import (
    app,
    get_storage_client_manager,
    get_temdb_client,
)


class ClientLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_is_shared_and_closed_on_shutdown(self) -> None:
        with (
            patch("temdb_proxy.app.TEMdbUseKeyClient") as constructor,
            patch("temdb_proxy.app.StorageClientManager") as manager_constructor,
        ):
            client = constructor.return_value
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            manager = manager_constructor.return_value

            async with app.router.lifespan_context(app) as state:
                first = Request({"type": "http", "state": state.copy()})
                second = Request({"type": "http", "state": state.copy()})
                self.assertIs(get_temdb_client(first), client)
                self.assertIs(get_temdb_client(second), client)
                self.assertIs(get_storage_client_manager(first), manager)
                self.assertIs(get_storage_client_manager(second), manager)
                manager_constructor.assert_called_once_with()
                manager.close.assert_not_called()
                constructor.assert_called_once()
                client.__aexit__.assert_not_awaited()

            client.__aexit__.assert_awaited_once()
            manager.close.assert_called_once_with()

    async def test_client_is_closed_when_lifespan_exits_with_error(self) -> None:
        with (
            patch("temdb_proxy.app.TEMdbUseKeyClient") as constructor,
            patch("temdb_proxy.app.StorageClientManager") as manager_constructor,
        ):
            client = constructor.return_value
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            manager = manager_constructor.return_value

            with self.assertRaisesRegex(RuntimeError, "test failure"):
                async with app.router.lifespan_context(app):
                    raise RuntimeError("test failure")

            client.__aexit__.assert_awaited_once()
            manager.close.assert_called_once_with()
