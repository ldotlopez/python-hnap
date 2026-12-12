import unittest
from unittest.mock import AsyncMock

from hnap import Camera, DeviceConfig, MethodCallError, Siren


class CameraUrlTests(unittest.TestCase):
    def setUp(self):
        self.camera = Camera(
            DeviceConfig(hostname="camera.local", password="p@ss/w:rd", port=8080)
        )

    def test_stream_url_is_rtsp_on_554(self):
        # Verified on a DCS-935L: play1.sdp is H.264 over RTSP, 404 over HTTP.
        self.assertEqual(
            self.camera.stream_url,
            "rtsp://admin:p%40ss%2Fw%3Ard@camera.local:554/play1.sdp",
        )

    def test_http_urls_escape_credentials(self):
        self.assertEqual(
            self.camera.picture_url,
            "http://admin:p%40ss%2Fw%3Ard@camera.local:8080/image/jpeg.cgi",
        )
        self.assertEqual(
            self.camera.mjpeg_url,
            "http://admin:p%40ss%2Fw%3Ard@camera.local:8080/video/mjpg.cgi",
        )
        self.assertEqual(self.camera.http_base_url, "http://camera.local:8080")


class SerialNumberTests(unittest.IsolatedAsyncioTestCase):
    def device(self, call):
        device = Siren(DeviceConfig(hostname="device.local", password="secret"))
        device.soap_client.is_authenticated = AsyncMock(return_value=True)
        device.soap_client.call = call
        return device

    async def test_reads_serial_number(self):
        call = AsyncMock(return_value={"SerialNumber": "ABC123"})
        device = self.device(call)

        self.assertEqual(await device.get_serial_number(), "ABC123")
        call.assert_awaited_once_with("GetDeviceSettings2")

    async def test_placeholder_serial_is_none(self):
        # DCH-S220 and DCS-935L both report "0".
        device = self.device(AsyncMock(return_value={"SerialNumber": "0"}))

        self.assertIsNone(await device.get_serial_number())

    async def test_missing_action_returns_none(self):
        device = self.device(AsyncMock(side_effect=MethodCallError("HTTP 400")))

        self.assertIsNone(await device.get_serial_number())


if __name__ == "__main__":
    unittest.main()
