import logging
import unittest
from unittest.mock import MagicMock, patch

import aiohttp

from hnap import AuthenticationError, DeviceConfig, MethodCallError, SoapClient
from hnap.cli import _configure_logging, _create_parser


def fake_session(*, status=200, text="<ok/>", error=None):
    response = MagicMock()
    response.status = status

    async def read_text():
        return text

    response.text = read_text

    class Request:
        async def __aenter__(self):
            if error is not None:
                raise error
            return response

        async def __aexit__(self, *exc_info):
            return False

    session = MagicMock()
    session.request = MagicMock(return_value=Request())
    return session


class RequestLoggingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(hostname="device.local", password="secret")

    async def test_successful_request_is_traced_without_body_or_secrets(self):
        client = SoapClient(self.config, http_client=fake_session())

        with self.assertLogs("hnap", level="DEBUG") as logs:
            await client.call_raw("Login", LoginPassword="secret-hash")

        output = "\n".join(logs.output)
        self.assertRegex(output, r"device\.local: Login -> HTTP 200 in \d+\.\d\d s")
        self.assertNotIn("secret", output)
        self.assertNotIn("<ok/>", output)

    async def test_transport_failure_is_traced_and_reraised(self):
        client = SoapClient(self.config, http_client=fake_session(error=TimeoutError()))

        with (
            self.assertLogs("hnap", level="DEBUG") as logs,
            self.assertRaises(TimeoutError),
        ):
            await client.call_raw("GetSirenAlarmSettings")

        self.assertRegex(
            "\n".join(logs.output),
            r"device\.local: GetSirenAlarmSettings failed after \d+\.\d\d s: "
            r"TimeoutError",
        )

    async def test_client_error_message_is_traced(self):
        client = SoapClient(
            self.config,
            http_client=fake_session(error=aiohttp.ClientError("refused")),
        )

        with (
            self.assertLogs("hnap", level="DEBUG") as logs,
            self.assertRaises(aiohttp.ClientError),
        ):
            await client.call_raw("GetSirenAlarmSettings")

        self.assertIn("GetSirenAlarmSettings failed after", "\n".join(logs.output))
        self.assertIn(": refused", "\n".join(logs.output))

    async def test_http_error_names_the_method(self):
        client = SoapClient(self.config, http_client=fake_session(status=500))

        with self.assertRaises(MethodCallError) as ctx:
            await client.call_raw("GetSirenAlarmSettings")

        self.assertEqual(
            str(ctx.exception.args[0]),
            "GetSirenAlarmSettings failed with HTTP status 500",
        )
        self.assertEqual(ctx.exception.args[1], 500)


class LoginAndSettingsLoggingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(hostname="device.local", password="secret")

    async def test_login_challenge_is_traced_and_error_omits_body(self):
        client = SoapClient(
            self.config,
            http_client=fake_session(status=500, text="<html>secret page</html>"),
        )

        with (
            self.assertLogs("hnap", level="DEBUG") as logs,
            self.assertRaises(AuthenticationError) as ctx,
        ):
            await client.authenticate()

        self.assertRegex(
            "\n".join(logs.output),
            r"device\.local: Login \(challenge\) -> HTTP 500 in \d+\.\d\d s",
        )
        self.assertEqual(
            str(ctx.exception), "Login challenge failed with HTTP status 500"
        )
        self.assertEqual(client._authenticated, 0)

    async def test_unexpected_settings_entries_are_skipped_with_warnings(self):
        client = SoapClient(self.config, http_client=fake_session())
        settings = {
            "GetDeviceSettingsResult": "OK",
            "ModuleTypes": {"string": "Audio Renderer", "int": "7"},
            "SOAPActions": {"string": 42},
        }

        with (
            patch.object(client, "call", return_value=settings),
            self.assertLogs("hnap", level="WARNING") as logs,
        ):
            info = await client._inspect_device()

        self.assertEqual(info["ModuleTypes"], ["Audio Renderer"])
        self.assertEqual(info["SOAPActions"], [])
        output = "\n".join(logs.output)
        self.assertIn(
            "device.local: skipping unexpected 'int' entry in device settings", output
        )
        self.assertIn(
            "device.local: skipping unexpected value in device settings: 42", output
        )


class CliVerboseTests(unittest.TestCase):
    def tearDown(self):
        logging.getLogger("hnap").setLevel(logging.NOTSET)

    def test_configure_logging_default_leaves_hnap_at_warning(self):
        with patch("hnap.cli.logging.basicConfig") as basic_config:
            _configure_logging(False)

        basic_config.assert_called_once_with()
        self.assertEqual(logging.getLogger("hnap").level, logging.NOTSET)

    def test_configure_logging_verbose_enables_debug(self):
        with patch("hnap.cli.logging.basicConfig"):
            _configure_logging(True)

        self.assertEqual(logging.getLogger("hnap").level, logging.DEBUG)

    def test_verbose_after_subcommand_is_rejected(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            _create_parser().parse_args(
                ["--hostname", "h", "--password", "p", "inspect", "-v"]
            )

    def test_verbose_is_off_by_default(self):
        args = _create_parser().parse_args(
            ["--hostname", "h", "--password", "p", "inspect"]
        )
        self.assertFalse(args.verbose)

    def test_verbose_flag(self):
        args = _create_parser().parse_args(
            ["-v", "--hostname", "h", "--password", "p", "inspect"]
        )
        self.assertTrue(args.verbose)


if __name__ == "__main__":
    unittest.main()
