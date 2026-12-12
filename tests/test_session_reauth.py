import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from hnap import (
    AuthenticationError,
    Device,
    DeviceConfig,
    MethodCallError,
    SessionRejectedError,
    Siren,
    SoapClient,
)


def envelope(method, result, **fields):
    body = "".join(f"<{key}>{value}</{key}>" for key, value in fields.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        f'<{method}Response xmlns="http://purenetworks.com/HNAP1/">'
        f"<{method}Result>{result}</{method}Result>{body}"
        f"</{method}Response>"
        "</soap:Body></soap:Envelope>"
    )


class FakeDevice:
    """Patches SoapClient so tests control login and call results."""

    def __init__(self, client, responses):
        self.client = client
        self.responses = list(responses)
        self.calls = []
        self.logins = 0

    async def login(self):
        self.logins += 1
        await asyncio.sleep(0)
        self.client._authenticated = time.monotonic()

    async def call_raw(self, method, **parameters):
        self.calls.append((method, parameters))
        await asyncio.sleep(0)
        return self.responses.pop(0)

    def install(self, test):
        for name, fake in (("_login", self.login), ("call_raw", self.call_raw)):
            patcher = patch.object(self.client, name, side_effect=fake)
            patcher.start()
            test.addCleanup(patcher.stop)


class SessionReauthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = DeviceConfig(hostname="device.local", password="secret")

    def make_siren(self, responses, authenticated=True):
        siren = Siren(self.config, http_client=AsyncMock())
        fake = FakeDevice(siren.soap_client, responses)
        fake.install(self)
        if authenticated:
            siren.soap_client._authenticated = time.monotonic()
        return siren, fake

    async def test_error_result_raises_session_rejected_and_invalidates_auth(self):
        siren, _ = self.make_siren([envelope("GetSirenAlarmSettings", "ERROR")])

        with self.assertRaises(SessionRejectedError):
            await siren.soap_client.call("GetSirenAlarmSettings")

        self.assertFalse(await siren.soap_client.is_authenticated())

    async def test_login_challenge_reply_is_session_rejected(self):
        # DCS-935L answers any call with a login challenge after dropping
        # the session (seen right after boot).
        challenge = envelope("Login", "OK", Challenge="c", Cookie="k", PublicKey="p")
        siren, fake = self.make_siren(
            [
                challenge,
                envelope("GetSirenAlarmSettings", "OK", IsSounding="true"),
            ]
        )

        self.assertTrue(await siren.is_playing())

        self.assertEqual(fake.logins, 1)
        self.assertEqual(len(fake.calls), 2)

    async def test_login_challenge_invalidates_auth(self):
        siren, _ = self.make_siren([envelope("Login", "OK", Challenge="c")])

        with self.assertRaises(SessionRejectedError):
            await siren.soap_client.call("GetSirenAlarmSettings")

        self.assertFalse(await siren.soap_client.is_authenticated())

    async def test_session_rejected_is_a_method_call_error(self):
        self.assertTrue(issubclass(SessionRejectedError, MethodCallError))

    async def test_login_error_is_not_session_rejected(self):
        siren, _ = self.make_siren([envelope("Login", "ERROR")])

        with self.assertRaises(MethodCallError) as ctx:
            await siren.soap_client.call("Login")

        self.assertNotIsInstance(ctx.exception, SessionRejectedError)

    async def test_other_failed_results_stay_method_call_error(self):
        siren, _ = self.make_siren([envelope("GetSirenAlarmSettings", "FAILED")])

        with self.assertRaises(MethodCallError) as ctx:
            await siren.soap_client.call("GetSirenAlarmSettings")

        self.assertNotIsInstance(ctx.exception, SessionRejectedError)
        self.assertTrue(await siren.soap_client.is_authenticated())

    async def test_read_recovers_after_one_rejection(self):
        siren, fake = self.make_siren(
            [
                envelope("GetSirenAlarmSettings", "ERROR"),
                envelope("GetSirenAlarmSettings", "OK", IsSounding="false"),
            ]
        )

        self.assertFalse(await siren.is_playing())

        self.assertEqual(fake.logins, 1)
        self.assertEqual(len(fake.calls), 2)

    async def test_recovery_is_logged_without_the_password(self):
        siren = Siren(self.config, http_client=AsyncMock())
        client = siren.soap_client
        client._authenticated = time.monotonic()
        responses = [
            envelope("GetSirenAlarmSettings", "ERROR"),
            envelope("GetSirenAlarmSettings", "OK", IsSounding="false"),
        ]

        async def login():
            client._authenticated = time.monotonic()

        with (
            patch.object(client, "_login", side_effect=login),
            patch.object(
                client, "call_raw", side_effect=lambda *a, **k: responses.pop(0)
            ),
            self.assertLogs("hnap", level="DEBUG") as logs,
        ):
            await siren.is_playing()

        output = "\n".join(logs.output)
        self.assertIn("device.local: device rejected GetSirenAlarmSettings", output)
        self.assertIn("session rejected during is_playing", output)
        self.assertIn("device.local: logging in as admin", output)
        self.assertIn("device.local: logged in", output)
        self.assertNotIn("secret", output)

    async def test_action_recovers_after_one_rejection(self):
        siren, fake = self.make_siren(
            [
                envelope("SetAlarmDismissed", "ERROR"),
                envelope("SetAlarmDismissed", "OK"),
            ]
        )

        await siren.stop()

        self.assertEqual(fake.logins, 1)
        self.assertEqual(len(fake.calls), 2)

    async def test_persistent_rejection_retries_only_once(self):
        siren, fake = self.make_siren([envelope("GetSirenAlarmSettings", "ERROR")] * 4)

        with self.assertRaises(SessionRejectedError):
            await siren.is_playing()

        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.logins, 1)

    async def test_concurrent_rejections_share_one_login(self):
        siren, fake = self.make_siren(
            [envelope("GetSirenAlarmSettings", "ERROR")] * 2
            + [envelope("GetSirenAlarmSettings", "OK", IsSounding="false")] * 2
        )

        results = await asyncio.gather(siren.is_playing(), siren.is_playing())

        self.assertEqual(results, [False, False])
        self.assertEqual(fake.logins, 1)

    async def test_late_rejection_does_not_discard_newer_login(self):
        siren = Siren(self.config, http_client=AsyncMock())
        client = siren.soap_client
        client._authenticated = time.monotonic()
        late_sent = asyncio.Event()
        release_late = asyncio.Event()
        logins = 0

        async def login():
            nonlocal logins
            logins += 1
            client._authenticated = time.monotonic()

        async def call_raw(method, **parameters):
            if method == "SetAlarmDismissed" and not late_sent.is_set():
                # Sent under the old login; its ERROR arrives after the
                # poll has already logged in again.
                late_sent.set()
                await release_late.wait()
                return envelope("SetAlarmDismissed", "ERROR")
            if method == "GetSirenAlarmSettings" and logins == 0:
                return envelope("GetSirenAlarmSettings", "ERROR")
            if method == "SetAlarmDismissed":
                return envelope("SetAlarmDismissed", "OK")
            return envelope("GetSirenAlarmSettings", "OK", IsSounding="false")

        with (
            patch.object(client, "_login", side_effect=login),
            patch.object(client, "call_raw", side_effect=call_raw),
            self.assertLogs("hnap", level="DEBUG") as logs,
        ):
            action = asyncio.create_task(siren.stop())
            await late_sent.wait()
            self.assertFalse(await siren.is_playing())
            self.assertEqual(logins, 1)
            release_late.set()
            await action

        self.assertEqual(logins, 1)
        self.assertTrue(await client.is_authenticated())
        self.assertIn(
            "device.local: ignoring late rejection of SetAlarmDismissed",
            "\n".join(logs.output),
        )

    async def test_reboot_forgets_login(self):
        siren, fake = self.make_siren(
            [
                envelope("Reboot", "OK"),
                envelope("GetSirenAlarmSettings", "OK", IsSounding="false"),
            ]
        )

        await siren.reboot()
        self.assertFalse(await siren.soap_client.is_authenticated())
        await siren.is_playing()

        self.assertEqual(fake.logins, 1)
        self.assertEqual(
            [call[0] for call in fake.calls], ["Reboot", "GetSirenAlarmSettings"]
        )

    async def test_failed_login_leaves_client_unauthenticated(self):
        client = SoapClient(self.config, http_client=AsyncMock())
        client._authenticated = time.monotonic()

        with patch.object(
            client, "_login", side_effect=AuthenticationError("bad password")
        ):
            with self.assertRaises(AuthenticationError):
                await client.authenticate(force=True)

        self.assertEqual(client._authenticated, 0)

    async def test_device_authenticate_forwards_force(self):
        device = Device(self.config, http_client=AsyncMock())
        with patch.object(
            device.soap_client, "authenticate", new=AsyncMock()
        ) as authenticate:
            await device.authenticate(force=True)

        authenticate.assert_awaited_once_with(force=True)

    async def test_device_call_authenticates_when_needed(self):
        siren, fake = self.make_siren(
            [envelope("GetSirenAlarmSettings", "OK")], authenticated=False
        )

        await siren.call("GetSirenAlarmSettings")

        self.assertEqual(fake.logins, 1)
        self.assertEqual(fake.calls[0][1], {"ModuleID": "1"})

    async def test_reboot_sends_reboot_action(self):
        siren, fake = self.make_siren([envelope("Reboot", "OK")])

        response = await siren.reboot()

        self.assertEqual(fake.calls, [("Reboot", {})])
        self.assertEqual(response["RebootResult"], "OK")


if __name__ == "__main__":
    unittest.main()
