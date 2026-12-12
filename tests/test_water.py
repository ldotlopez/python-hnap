import unittest
from unittest.mock import AsyncMock, patch

from hnap import DeviceConfig, DeviceFactory, DeviceType, MethodCallError, Water
from hnap.devices import parse_water_state

# GetDeviceSettings from a DCH-S160 (A2, firmware 1.23), trimmed; published in
# the ioBroker.mydlink adapter's test fixtures.
DCH_S160_SETTINGS = {
    "GetDeviceSettingsResult": "OK",
    "Type": "ConnectedHomeClient",
    "ModelDescription": "D-Link Water Detector",
    "ModelName": "DCH-S160",
    "FirmwareVersion": "1.23",
    "HardwareVersion": "A2",
    "ModuleTypes": "Environmental Sensor",
}


class ParseWaterStateTests(unittest.TestCase):
    def test_true_and_false(self):
        self.assertIs(parse_water_state({"IsWater": "true"}), True)
        self.assertIs(parse_water_state({"IsWater": "false"}), False)
        self.assertIs(parse_water_state({"IsWater": "True"}), True)

    def test_unexpected_answers_raise_instead_of_reading_dry(self):
        for response in ({}, {"IsWater": None}, {"IsWater": "1"}, {"IsWater": ""}):
            with self.subTest(response=response):
                with self.assertRaises(MethodCallError):
                    parse_water_state(response)


class WaterDeviceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(hostname="water.local", password="secret")

    @patch("hnap.devices.SoapClient")
    async def test_dch_s160_module_type_is_discovered_as_water(self, soap_client):
        soap_client.return_value.device_info = AsyncMock(return_value=DCH_S160_SETTINGS)

        device = await DeviceFactory(config=self.config)

        self.assertIsInstance(device, Water)
        self.assertEqual(device.device_type, DeviceType.WATER)

    async def test_is_active_calls_water_detector_state_with_module_id(self):
        soap_client = AsyncMock()
        soap_client.is_authenticated.return_value = True
        soap_client.call.return_value = {
            "GetWaterDetectorStateResult": "OK",
            "IsWater": "true",
        }
        device = Water(self.config, soap_client=soap_client)

        self.assertIs(await device.is_active(), True)
        soap_client.call.assert_awaited_once_with("GetWaterDetectorState", ModuleID="1")
