import unittest
from unittest.mock import AsyncMock, patch

from hnap import Device, DeviceConfig, SoapClient


class SoapClientSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(hostname="device.local", password="secret")

    async def test_start_creates_owned_session_once_and_close_releases_it(self):
        session = AsyncMock()
        with patch(
            "hnap.soapclient.aiohttp.ClientSession", return_value=session
        ) as factory:
            client = SoapClient(self.config)

            self.assertIsNone(client.http_client)
            self.assertIs(await client.start(), session)
            self.assertIs(await client.start(), session)
            factory.assert_called_once_with()

            await client.close()

        session.close.assert_awaited_once_with()
        self.assertIsNone(client.http_client)

    async def test_caller_owned_session_is_not_closed(self):
        session = AsyncMock()
        client = SoapClient(self.config, http_client=session)

        self.assertIs(await client.start(), session)
        await client.close()

        session.close.assert_not_awaited()
        self.assertIs(client.http_client, session)

    async def test_async_context_manager_starts_and_closes_owned_session(self):
        session = AsyncMock()
        with patch("hnap.soapclient.aiohttp.ClientSession", return_value=session):
            client = SoapClient(self.config)

            async with client as entered:
                self.assertIs(entered, client)
                self.assertIs(client.http_client, session)
                session.close.assert_not_awaited()

        session.close.assert_awaited_once_with()

    async def test_device_context_manager_starts_and_closes_session(self):
        session = AsyncMock()
        device = Device(self.config)
        with patch("hnap.soapclient.aiohttp.ClientSession", return_value=session):
            async with device as entered:
                self.assertIs(entered, device)
                self.assertIs(device.http_client, session)
                session.close.assert_not_awaited()

        session.close.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
