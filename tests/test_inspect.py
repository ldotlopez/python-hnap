import unittest

import aiohttp

from hnap import AuthenticationError
from hnap.inspect import (
    REDACTED,
    collect,
    element_names,
    parse_response,
    plan_actions,
    redact,
    string_list,
)

NS = "http://purenetworks.com/HNAP1/"


def envelope(method, inner):
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<soap:Body><{method}Response xmlns="{NS}">{inner}'
        f"</{method}Response></soap:Body></soap:Envelope>"
    )


def result(method, value, extra=""):
    return envelope(method, f"<{method}Result>{value}</{method}Result>{extra}")


DEVICE_SETTINGS = result(
    "GetDeviceSettings",
    "OK",
    "<ModelName>DCH-S999</ModelName>"
    "<DeviceMacId>90:8D:78:12:34:56</DeviceMacId>"
    "<ModuleTypes><string>Water Sensor</string></ModuleTypes>"
    "<SOAPActions>"
    f"<string>{NS}GetDeviceSettings</string>"
    f"<string>{NS}GetModuleSOAPActions</string>"
    f"<string>{NS}GetWaterDetectorState</string>"
    f"<string>{NS}GetNeedsModule</string>"
    f"<string>{NS}SetFactoryDefault</string>"
    f"<string>{NS}Reboot</string>"
    "</SOAPActions>",
)


class FakeClient:
    """Answers HNAP calls from canned XML; records every call made."""

    def __init__(self, responses, *, login_error=None):
        self.responses = responses
        self.login_error = login_error
        self.calls = []
        self.logins = 0
        self.config = type("Config", (), {"request_timeout": 1})()
        self.HNAP_AUTH = {"url": "http://device.local:80/HNAP1/"}
        self.HNAP1_XMLNS = NS

    def _build_method_envelope(self, method, **params):
        return ""

    async def start(self):
        return FakeHTTP()

    async def authenticate(self, force=False):
        if self.login_error:
            raise self.login_error
        self.logins += 1

    async def call_raw(self, method, **params):
        self.calls.append((method, params))
        answer = self.responses[method]
        return answer(params) if callable(answer) else answer


class FakeHTTP:
    def post(self, url, **kwargs):
        raise aiohttp.ClientConnectionError("no route")


async def no_pause(_seconds):
    return None


class PureHelperTests(unittest.TestCase):
    def test_parse_response_returns_result_and_content(self):
        value, content = parse_response(
            "GetX", result("GetX", "OK", "<IsWater>true</IsWater>")
        )
        self.assertEqual(value, "OK")
        self.assertEqual(content["IsWater"], "true")
        self.assertNotIn("@xmlns", content)

    def test_element_names_describe_unexpected_replies(self):
        body = envelope("Other", "<Fault>x</Fault>")
        self.assertEqual(
            element_names(body),
            ["soap:Envelope", "soap:Body", "OtherResponse", "Fault"],
        )

    def test_string_list_flattens_hnap_lists(self):
        self.assertEqual(string_list({"string": ["a", "b"]}), ["a", "b"])
        self.assertEqual(string_list({"string": "a"}), ["a"])
        self.assertEqual(string_list(None), [])

    def test_plan_calls_only_read_only_actions_with_owner_module(self):
        to_call, skipped = plan_actions(
            ["GetDeviceSettings", "GetA", "IsB", "SetC", "Reboot"],
            {"2": ["GetA"]},
        )
        self.assertEqual(to_call, [("GetA", "2"), ("IsB", "1")])
        self.assertEqual(skipped, ["Reboot", "SetC"])

    def test_redact_hides_secrets_macs_public_ips_and_hostname(self):
        data = {
            "AdminPassword": "hunter2",
            "WiFiSSID": "HomeNet",
            "PingTimeout": "5",
            "Mac": "90:8D:78:12:34:56",
            "Wan": "8.8.8.8",
            "Lan": "192.168.1.10",
            "Url": "http://mysiren.local/",
            "Nested": [{"PIN": "123456"}],
        }
        out = redact(data, "mysiren.local")
        self.assertEqual(out["AdminPassword"], REDACTED)
        self.assertEqual(out["WiFiSSID"], REDACTED)
        self.assertEqual(out["PingTimeout"], "5")
        self.assertEqual(out["Mac"], "90:8D:78:xx:xx:xx")
        self.assertEqual(out["Wan"], "<public-ip>")
        self.assertEqual(out["Lan"], "192.168.1.10")
        self.assertEqual(out["Url"], "http://<host>/")
        self.assertEqual(out["Nested"], [{"PIN": REDACTED}])


class CollectTests(unittest.IsolatedAsyncioTestCase):
    def responses(self):
        def needs_module(params):
            # Only answers without ModuleID, as some devices do.
            return result("GetNeedsModule", "ERROR" if params else "OK")

        return {
            "GetDeviceSettings": DEVICE_SETTINGS,
            "GetModuleSOAPActions": result(
                "GetModuleSOAPActions",
                "OK",
                "<ModuleSOAPList><SOAPActions>"
                f"<Action>{NS}GetWaterDetectorState</Action>"
                "</SOAPActions></ModuleSOAPList>",
            ),
            "GetWaterDetectorState": result(
                "GetWaterDetectorState", "OK", "<IsWater>false</IsWater>"
            ),
            "GetNeedsModule": needs_module,
        }

    async def test_collects_read_only_actions_and_never_calls_others(self):
        client = FakeClient(self.responses())

        report = (await collect(client, pause=no_pause)).to_dict()

        called = {method for method, _ in client.calls}
        self.assertNotIn("SetFactoryDefault", called)
        self.assertNotIn("Reboot", called)
        self.assertEqual(report["skipped_actions"], ["Reboot", "SetFactoryDefault"])
        self.assertEqual(report["module_types"], ["Water Sensor"])
        self.assertTrue(report["actions"]["GetWaterDetectorState"]["ok"])
        self.assertEqual(
            report["actions"]["GetWaterDetectorState"]["attempts"][0]["response"][
                "IsWater"
            ],
            "false",
        )
        self.assertIn("error", report["unauthenticated"])

    async def test_retries_without_module_id_after_login_renewal(self):
        client = FakeClient(self.responses())

        report = (await collect(client, pause=no_pause)).to_dict()

        attempts = report["actions"]["GetNeedsModule"]["attempts"]
        self.assertEqual([a["params"] for a in attempts], [{"ModuleID": "1"}, {}])
        self.assertEqual([a["result"] for a in attempts], ["ERROR", "OK"])
        self.assertTrue(report["actions"]["GetNeedsModule"]["ok"])
        self.assertEqual(client.logins, 2)  # initial login + renewal

    async def test_failed_login_still_returns_report(self):
        client = FakeClient({}, login_error=AuthenticationError("failed"))

        report = (await collect(client, pause=no_pause)).to_dict()

        self.assertEqual(
            report["login"], {"ok": False, "error": "AuthenticationError: failed"}
        )
        self.assertEqual(client.calls, [])

    async def test_stops_after_repeated_transport_failures(self):
        responses = self.responses()

        def gone(_params):
            raise aiohttp.ClientConnectionError("refused")

        for method in ("GetA", "GetB", "GetC", "GetD"):
            responses[method] = gone
        responses["GetDeviceSettings"] = result(
            "GetDeviceSettings",
            "OK",
            "<SOAPActions>"
            + "".join(
                f"<string>{NS}{m}</string>" for m in ("GetA", "GetB", "GetC", "GetD")
            )
            + "</SOAPActions>",
        )
        client = FakeClient(responses)

        report = (await collect(client, pause=no_pause)).to_dict()

        self.assertEqual(list(report["actions"]), ["GetA", "GetB", "GetC"])
        self.assertEqual(report["not_called"], ["GetD"])
        # Not listed by the device, so never called (DCS-935L answers HTTP 400).
        self.assertNotIn("GetModuleSOAPActions", {m for m, _ in client.calls})


if __name__ == "__main__":
    unittest.main()
