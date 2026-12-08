import unittest
from unittest.mock import AsyncMock, patch

from hnap import DeviceConfig, DeviceFactory, DeviceType, Motion, Siren


class DeviceFactoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(
            hostname="device.local",
            password="secret",
            username="operator",
            port=8080,
            request_timeout=5,
            session_lifetime=120,
        )

    @patch("hnap.devices.SoapClient")
    async def test_explicit_type_skips_discovery(self, soap_client):
        client = soap_client.return_value
        client.device_info = AsyncMock()

        device = await DeviceFactory(
            DeviceType.SIREN, config=self.config, module_id="2"
        )

        self.assertIsInstance(device, Siren)
        self.assertEqual(device.device_type, DeviceType.SIREN)
        self.assertEqual(device.config, self.config)
        self.assertEqual(device.module_id, "2")
        client.device_info.assert_not_awaited()

    @patch("hnap.devices.SoapClient")
    async def test_none_autodiscovers_and_caches_info(self, soap_client):
        info = {"ModuleTypes": ["Motion Sensor"]}
        client = soap_client.return_value
        client.device_info = AsyncMock(return_value=info)

        device = await DeviceFactory(config=self.config)

        self.assertIsInstance(device, Motion)
        self.assertEqual(device.device_type, DeviceType.MOTION)
        self.assertIs(await device.get_info(), info)
        client.device_info.assert_awaited_once_with()

    @patch("hnap.devices.SoapClient")
    async def test_unknown_discovered_type_raises_and_closes_client(self, soap_client):
        client = soap_client.return_value
        client.device_info = AsyncMock(return_value={"ModuleTypes": ["Unknown"]})
        client.close = AsyncMock()

        with self.assertRaisesRegex(TypeError, "Unsupported device module types"):
            await DeviceFactory(config=self.config)

        client.close.assert_awaited_once_with()

    async def test_factory_rejects_non_enum_type(self):
        with self.assertRaisesRegex(TypeError, "DeviceType or None"):
            await DeviceFactory("siren", config=self.config)


if __name__ == "__main__":
    unittest.main()
