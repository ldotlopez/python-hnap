#
# Copyright (C) 2021 Luis López <luis@cuarentaydos.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 3
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation,
# Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301, USA.

"""Collect a shareable report from an HNAP device, to add support for it.

Run it as ``python -m hnap.inspect HOSTNAME [-u USERNAME] [-p PASSWORD]``.

Only read-only actions (names starting with ``Get`` or ``Is``) are called:
nothing on the device is changed. Unless ``--no-redact`` is given, secrets
and identifiers are removed from the report so it can be posted in a public
issue: values of secret-looking fields, the second half of MAC addresses
(the vendor prefix is kept), public IP addresses and the given hostname.
"""

import argparse
import asyncio
import dataclasses
import datetime
import getpass
import ipaddress
import json
import logging
import os
import re
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

import aiohttp
import xmltodict

from .config import DeviceConfig
from .const import DEFAULT_MODULE_ID, DEFAULT_PORT, DEFAULT_USERNAME
from .soapclient import AuthenticationError, MethodCallError, SoapClient

READ_ONLY_PREFIXES = ("Get", "Is")
# Collected on their own before the read-only sweep.
COLLECTED_SEPARATELY = frozenset({"GetDeviceSettings", "GetModuleSOAPActions"})
SUCCESS_RESULTS = frozenset({"ok", "success"})
# Consecutive transport failures after which the device is considered gone.
MAX_TRANSPORT_FAILURES = 3
# Pause between requests: these devices have small embedded HTTP servers.
REQUEST_PAUSE = 0.2

REDACTED = "<redacted>"
_SECRET_KEY = re.compile(
    r"pass|pwd|key|secret|token|psk|cookie|challenge|ssid|serial|e-?mail"
    r"|user|account|nickname|pin(?!g)|latitude|longitude",
    re.IGNORECASE,
)
# Keeps the vendor prefix (first three octets) and masks the rest.
_MAC = re.compile(
    r"\b((?:[0-9A-Fa-f]{2}([:-])){3})((?:[0-9A-Fa-f]{2}\2){2}[0-9A-Fa-f]{2})\b"
)
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_TRANSPORT_ERRORS = (aiohttp.ClientError, TimeoutError, OSError)


@dataclass(frozen=True)
class Attempt:
    """One call of an action with one set of parameters."""

    params: Mapping[str, str]
    result: str | None = None
    response: Any = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and (self.result or "").lower() in SUCCESS_RESULTS


@dataclass(frozen=True)
class ActionReport:
    action: str
    attempts: tuple[Attempt, ...]

    @property
    def ok(self) -> bool:
        return any(attempt.ok for attempt in self.attempts)


@dataclass(frozen=True)
class Report:
    tool: str
    hnap_version: str
    generated_at: str
    redacted: bool
    unauthenticated: Mapping[str, Any] = field(default_factory=dict)
    login: Mapping[str, Any] = field(default_factory=dict)
    device_settings: Any = None
    module_types: tuple[str, ...] = ()
    modules: Mapping[str, Any] = field(default_factory=dict)
    actions: tuple[ActionReport, ...] = ()
    skipped_actions: tuple[str, ...] = ()
    not_called: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["actions"] = {
            action.action: {
                "ok": action.ok,
                "attempts": [dataclasses.asdict(a) for a in action.attempts],
            }
            for action in self.actions
        }
        return _as_json_types(data)


# --- Pure helpers ---------------------------------------------------------


def _as_json_types(data: Any) -> Any:
    """Turn tuples into lists so the dict matches its JSON form."""
    if isinstance(data, Mapping):
        return {key: _as_json_types(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [_as_json_types(item) for item in data]
    return data


def _child(node: Any, name: str) -> Any:
    """Return the child whose tag, without namespace prefix, is ``name``."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key.split(":")[-1] == name:
                return value
    raise ValueError(f"missing <{name}> element")


def parse_response(method: str, body: str) -> tuple[str | None, Any]:
    """Return the ``<method>Result`` value and the response content."""
    document = xmltodict.parse(body)
    content = _child(_child(_child(document, "Envelope"), "Body"), f"{method}Response")
    if not isinstance(content, Mapping):
        return None, content
    content = {k: v for k, v in content.items() if not k.startswith("@")}
    result = content.get(f"{method}Result")
    return (result if isinstance(result, str) else None), content


def element_names(body: str, limit: int = 8) -> list[str]:
    """First distinct XML element names of a reply, to describe its shape."""
    names = dict.fromkeys(re.findall(r"<([A-Za-z_][\w:.-]*)", body))
    return list(names)[:limit]


def string_list(value: Any) -> list[str]:
    """Flatten HNAP lists such as ``{"string": [...]}`` or ``{"Action": ...}``."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for v in value for item in string_list(v)]
    if isinstance(value, Mapping):
        return [
            item
            for key, v in value.items()
            if not key.startswith("@")
            for item in string_list(v)
        ]
    return []


def action_name(soap_action: str) -> str:
    """``http://purenetworks.com/HNAP1/GetX`` -> ``GetX``."""
    return soap_action.rstrip("/").rsplit("/", 1)[-1]


def plan_actions(
    device_actions: Iterable[str], module_actions: Mapping[str, Iterable[str]]
) -> tuple[list[tuple[str, str]], list[str]]:
    """Split actions into read-only calls ``(action, module_id)`` and skipped.

    An action listed by a module is called with that module's ID; one listed
    only by the device uses the default module ID.
    """
    owner: dict[str, str] = {}
    for module_id, actions in module_actions.items():
        for action in actions:
            owner.setdefault(action, module_id)
    for action in device_actions:
        owner.setdefault(action, DEFAULT_MODULE_ID)

    to_call, skipped = [], []
    for action in sorted(owner):
        if action in COLLECTED_SEPARATELY:
            continue
        if action.startswith(READ_ONLY_PREFIXES):
            to_call.append((action, owner[action]))
        else:
            skipped.append(action)
    return to_call, skipped


def _redact_text(text: str, hostname: str | None) -> str:
    if hostname:
        text = re.sub(rf"(?<![\w.-]){re.escape(hostname)}(?![\w-])", "<host>", text)
    text = _MAC.sub(
        lambda m: m.group(1) + re.sub(r"[0-9A-Fa-f]", "x", m.group(3)), text
    )

    def _ip(match: re.Match) -> str:
        try:
            address = ipaddress.ip_address(match.group(0))
        except ValueError:
            return match.group(0)
        is_local = address.is_private or address.is_loopback
        return match.group(0) if is_local or address.is_unspecified else "<public-ip>"

    return _IPV4.sub(_ip, text)


def redact(data: Any, hostname: str | None = None) -> Any:
    """Return a copy of ``data`` safe to share publicly."""
    if isinstance(data, Mapping):
        return {
            key: (
                REDACTED
                if _SECRET_KEY.search(str(key)) and isinstance(value, str) and value
                else redact(value, hostname)
            )
            for key, value in data.items()
        }
    if isinstance(data, (list, tuple)):
        return [redact(item, hostname) for item in data]
    if isinstance(data, str):
        return _redact_text(data, hostname)
    return data


def _describe(err: BaseException) -> str:
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__


# --- Collection (talks to the device through SoapClient) ------------------


class _Collector:
    def __init__(
        self,
        client: SoapClient,
        *,
        progress: Callable[[str], None],
        pause: Callable[[float], Awaitable[None]],
    ):
        self.client = client
        self.progress = progress
        self.pause = pause

    async def relogin(self) -> None:
        """Renew the login; a refused login is reported, not fatal."""
        try:
            await self.client.authenticate(force=True)
        except (AuthenticationError, MethodCallError) as err:
            self.progress(f"Login renewal failed: {_describe(err)}")

    async def call(self, method: str, **params: str) -> Attempt:
        await self.pause(REQUEST_PAUSE)
        try:
            body = await self.client.call_raw(method, **params)
        except MethodCallError as err:
            return Attempt(params=params, error=_describe(err))
        try:
            result, response = parse_response(method, body)
        except Exception as err:  # unexpected reply: keep going, note its shape
            return Attempt(
                params=params,
                error=(
                    f"unexpected response ({len(body)} bytes, elements: "
                    f"{', '.join(element_names(body)) or 'none'}): {_describe(err)}"
                ),
            )
        return Attempt(params=params, result=result, response=response)

    async def probe_unauthenticated(self) -> dict[str, Any]:
        """POST GetDeviceSettings without login, as discovery checks do."""
        http_client = await self.client.start()
        method = "GetDeviceSettings"
        try:
            async with http_client.post(
                self.client.HNAP_AUTH["url"],
                headers={
                    "Content-Type": "text/xml; charset=utf-8",
                    "SOAPAction": f'"{self.client.HNAP1_XMLNS}{method}"',
                },
                data=self.client._build_method_envelope(method),
                timeout=aiohttp.ClientTimeout(total=self.client.config.request_timeout),
            ) as response:
                body = await response.text()
                status = response.status
        except _TRANSPORT_ERRORS as err:
            return {"error": _describe(err)}
        try:
            result, content = parse_response(method, body)
        except Exception:
            return {"http_status": status, "body_bytes": len(body)}
        return {"http_status": status, "result": result, "device_settings": content}

    async def read_action(self, action: str, module_id: str) -> ActionReport:
        attempts = [await self.call(action, ModuleID=module_id)]
        if not attempts[0].ok and attempts[0].result is not None:
            # A rejected call may also mean the device dropped the login:
            # renew it so the retry and later actions are judged fairly.
            await self.relogin()
            attempts.append(await self.call(action))
        if not attempts[-1].ok and attempts[-1].result is not None:
            await self.relogin()
        return ActionReport(action=action, attempts=tuple(attempts))


async def collect(
    client: SoapClient,
    *,
    progress: Callable[[str], None] = lambda message: None,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Report:
    """Gather everything a new device type needs, calling read-only actions."""
    collector = _Collector(client, progress=progress, pause=pause)
    report = {
        "tool": "hnap.inspect",
        "hnap_version": _hnap_version(),
        "generated_at": datetime.datetime.now(datetime.UTC).isoformat(
            timespec="seconds"
        ),
        "redacted": False,
    }

    progress("Reading GetDeviceSettings without login")
    report["unauthenticated"] = await collector.probe_unauthenticated()

    progress("Logging in")
    try:
        await client.authenticate()
    except (AuthenticationError, MethodCallError, *_TRANSPORT_ERRORS) as err:
        report["login"] = {"ok": False, "error": _describe(err)}
        return Report(**report)
    report["login"] = {"ok": True}

    try:
        device_actions, module_actions = await _read_device_settings(collector, report)
    except _TRANSPORT_ERRORS as err:
        report["error"] = f"device stopped responding: {_describe(err)}"
        return Report(**report)

    to_call, skipped = plan_actions(device_actions, module_actions)
    report["skipped_actions"] = tuple(skipped)
    report["actions"], report["not_called"] = await _read_actions(collector, to_call)
    return Report(**report)


async def _read_device_settings(
    collector: _Collector, report: dict[str, Any]
) -> tuple[list[str], dict[str, list[str]]]:
    progress = collector.progress
    progress("Reading GetDeviceSettings")
    settings = await collector.call("GetDeviceSettings")
    report["device_settings"] = dataclasses.asdict(settings)
    content = settings.response if isinstance(settings.response, Mapping) else {}
    module_types = string_list(content.get("ModuleTypes"))
    device_actions = [action_name(a) for a in string_list(content.get("SOAPActions"))]
    report["module_types"] = tuple(module_types)

    modules: dict[str, Any] = {}
    module_actions: dict[str, list[str]] = {}
    # Some devices (e.g. DCS-935L) do not list it and answer HTTP 400.
    module_ids = (
        range(1, max(1, len(module_types)) + 1)
        if "GetModuleSOAPActions" in device_actions
        else ()
    )
    for index in module_ids:
        module_id = str(index)
        progress(f"Reading GetModuleSOAPActions for module {module_id}")
        attempt = await collector.call("GetModuleSOAPActions", ModuleID=module_id)
        modules[module_id] = dataclasses.asdict(attempt)
        if attempt.ok:
            module_list = attempt.response.get("ModuleSOAPList")
            if not isinstance(module_list, Mapping):
                module_list = {}
            module_actions[module_id] = [
                action_name(a) for a in string_list(module_list.get("SOAPActions"))
            ]
    report["modules"] = modules
    return device_actions, module_actions


async def _read_actions(
    collector: _Collector, to_call: list[tuple[str, str]]
) -> tuple[tuple[ActionReport, ...], tuple[str, ...]]:
    """Call each read-only action; stop if the device stops responding."""
    progress = collector.progress
    actions: list[ActionReport] = []
    not_called: tuple[str, ...] = ()
    transport_failures = 0
    for position, (action, module_id) in enumerate(to_call, start=1):
        if transport_failures >= MAX_TRANSPORT_FAILURES:
            not_called = tuple(name for name, _ in to_call[position - 1 :])
            progress("Device stopped responding; remaining actions not called")
            break
        try:
            action_report = await collector.read_action(action, module_id)
        except _TRANSPORT_ERRORS as err:
            transport_failures += 1
            action_report = ActionReport(
                action=action,
                attempts=(
                    Attempt(params={"ModuleID": module_id}, error=_describe(err)),
                ),
            )
        else:
            transport_failures = 0
        status = "ok" if action_report.ok else "failed"
        progress(f"[{position}/{len(to_call)}] {action}: {status}")
        actions.append(action_report)
    return tuple(actions), not_called


def _hnap_version() -> str:
    try:
        return metadata.version("hnap")
    except metadata.PackageNotFoundError:
        return "unknown"


# --- Entry point ----------------------------------------------------------


def _create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hnap.inspect",
        description=(
            "Collect a report from an HNAP device so support for it can be "
            "added. Only read-only actions are called; secrets are redacted."
        ),
    )
    parser.add_argument("hostname", help="Device IP address or hostname")
    parser.add_argument(
        "-u", "--username", default=DEFAULT_USERNAME, help="Default: %(default)s"
    )
    parser.add_argument(
        "-p",
        "--password",
        "--pin",
        dest="password",
        help=(
            "Device password or PIN (often printed on the device label). "
            "Defaults to $HNAP_PASSWORD, otherwise it is asked for."
        ),
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "-o", "--output", help="Write the JSON report to this file (default: stdout)"
    )
    parser.add_argument(
        "--no-redact",
        action="store_true",
        help="Keep secrets and identifiers in the report (do not share it)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Log HNAP requests (debug)"
    )
    return parser


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


async def _run(args: argparse.Namespace, password: str) -> Report:
    config = DeviceConfig(
        hostname=args.hostname,
        password=password,
        username=args.username,
        port=args.port,
    )
    async with SoapClient(config) as client:
        return await collect(client, progress=_progress)


def main(argv: list[str] | None = None) -> int:
    args = _create_parser().parse_args(argv)
    logging.basicConfig()
    if args.verbose:
        logging.getLogger("hnap").setLevel(logging.DEBUG)

    password = args.password or os.environ.get("HNAP_PASSWORD")
    if not password:
        password = getpass.getpass(f"Password or PIN for {args.hostname}: ")

    report = asyncio.run(_run(args, password)).to_dict()
    if not args.no_redact:
        report = redact(report, args.hostname)
        report["redacted"] = True
    text = json.dumps(report, indent=2, ensure_ascii=False, default=str)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        _progress(f"Report written to {args.output}")
    else:
        print(text)

    if report.get("error"):
        _progress(f"Incomplete report: {report['error']}")
    if not report["login"].get("ok"):
        _progress(f"Login failed: {report['login'].get('error')}")
        return 1
    if args.no_redact:
        _progress("Report is NOT redacted: do not share it publicly.")
    else:
        _progress("Secrets were redacted; please review the report before sharing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
