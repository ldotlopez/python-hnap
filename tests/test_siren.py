import unittest
from unittest.mock import AsyncMock

from hnap import DeviceConfig, Siren, SirenSettings, SirenSound

# GetSirenAlarmSettings as returned by a DCH-S220 (A2, firmware 1.23).
DCH_S220_RESPONSE = {
    "GetSirenAlarmSettingsResult": "OK",
    "ModuleID": "1",
    "NickName": "Siren",
    "Description": "Siren Alarm 1",
    "SupportedSound": {"int": ["1", "2", "3", "4", "5", "6"]},
    "DefaultSound": "5",
    "Volume": "50",
    "Duration": "30",
    "OPStatus": "true",
    "IsSounding": "false",
}


class SirenSettingsTests(unittest.TestCase):
    def test_parses_dch_s220_response(self):
        settings = SirenSettings.from_response(DCH_S220_RESPONSE)

        self.assertEqual(
            settings,
            SirenSettings(
                is_sounding=False,
                enabled=True,
                default_sound=SirenSound.DOOR_CHIME,
                volume=50,
                duration=30,
                supported_sounds=tuple(SirenSound),
            ),
        )

    def test_tolerates_missing_and_unknown_values(self):
        settings = SirenSettings.from_response(
            {"IsSounding": "true", "SupportedSound": {"int": "2"}, "DefaultSound": "99"}
        )

        self.assertTrue(settings.is_sounding)
        self.assertTrue(settings.enabled)
        self.assertIsNone(settings.default_sound)
        self.assertIsNone(settings.volume)
        self.assertIsNone(settings.duration)
        self.assertEqual(settings.supported_sounds, (SirenSound.FIRE,))


class SirenTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_settings_and_is_playing_use_one_request_each(self):
        siren = Siren(DeviceConfig(hostname="siren.local", password="secret"))
        siren.soap_client.is_authenticated = AsyncMock(return_value=True)
        siren.soap_client.call = AsyncMock(return_value=DCH_S220_RESPONSE)

        settings = await siren.get_settings()
        playing = await siren.is_playing()

        self.assertEqual(settings.volume, 50)
        self.assertFalse(playing)
        self.assertEqual(siren.soap_client.call.await_count, 2)
        siren.soap_client.call.assert_awaited_with(
            "GetSirenAlarmSettings", ModuleID="1"
        )


if __name__ == "__main__":
    unittest.main()
