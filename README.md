# Python clients for HNAP devices

<!-- Code and releases -->
[![PyPI - Version](https://img.shields.io/pypi/v/hnap?include_prereleases)](https://pypi.org/project/hnap/)
[![Python versions](https://img.shields.io/pypi/pyversions/hnap)](https://pypi.org/project/hnap/)
[![GitHub Release](https://img.shields.io/github/v/release/ldotlopez/python-hnap?include_prereleases)](https://github.com/ldotlopez/python-hnap/releases)
[![License](https://img.shields.io/github/license/ldotlopez/python-hnap)](LICENSE)

[![CI](https://github.com/ldotlopez/python-hnap/actions/workflows/ci.yml/badge.svg)](https://github.com/ldotlopez/python-hnap/actions/workflows/ci.yml)
[![Release](https://github.com/ldotlopez/python-hnap/actions/workflows/release.yml/badge.svg)](https://github.com/ldotlopez/python-hnap/actions/workflows/release.yml)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

<!-- Sponsors -->
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-zepolson-FFDD00?logo=buymeacoffee&logoColor=black)](https://www.buymeacoffee.com/zepolson)

Generic HNAP client and specialized clients for motion sensors, sirens,
routers, water detectors and more.

## Async devices

All network operations are asynchronous. Pass a `DeviceType` to construct a
known device without querying it first:

```python
import asyncio

from hnap import DeviceConfig, DeviceFactory, DeviceType

async def main():
    config = DeviceConfig(hostname="192.0.2.10", password="secret")
    siren = await DeviceFactory(DeviceType.SIREN, config=config)

    async with siren:
        settings = await siren.get_settings()
        print(settings.is_sounding, settings.default_sound, settings.volume)

asyncio.run(main())
```

`Siren.get_settings()` returns a frozen `SirenSettings` from one
`GetSirenAlarmSettings` request: `is_sounding`, `enabled`, and the defaults
configured on the device (`default_sound`, `volume` 0-100, `duration` in
seconds, `supported_sounds`). Values the device omits are `None`.

`Water.is_active()` reads `GetWaterDetectorState` on water leak detectors
(DCH-S160, discovered by their `Environmental Sensor` module type). Support is
experimental: it has not been tested on hardware yet. Any answer other than
`IsWater` `true` or `false` raises `MethodCallError`, so an unexpected
response never reads as "no water". To check a detector, call the action with
the probe dry and then wet:

```console
HNAP_PASSWORD=<PIN> python -m hnap --hostname <device> call GetWaterDetectorState --param ModuleID 1
```

To use your own `aiohttp.ClientSession`, pass it to `SoapClient`. The session
remains caller-owned and is closed by its context manager:

```python
import asyncio

import aiohttp
from hnap import DeviceConfig, SoapClient


async def main():
    config = DeviceConfig(hostname="192.0.2.10", password="secret")
    async with aiohttp.ClientSession() as http_client:
        async with SoapClient(config, http_client=http_client) as client:
            print(await client.device_info())


asyncio.run(main())
```

`DeviceConfig` retains connection settings independently of authentication
state. Authentication is handled automatically when a protected operation
needs it; you do not need to call `authenticate()` first. Operations are not
retried after transport errors because the device may have completed an action
even if its response was lost.

### Session re-authentication

Devices forget their HNAP login when they reboot. When an authenticated call
returns `ERROR`, or the device answers it with a login challenge instead (as a
DCS-935L camera does), the client raises `SessionRejectedError` (a `MethodCallError`)
internally, logs in again and retries the call once. This applies to reads and
actions alike: the device answered and refused the request, so it did not run.
If the device still rejects it, `SessionRejectedError` reaches the caller and
the next protected call logs in again. Concurrent callers share a single login.
A session passed as `http_client` is never closed by HNAP, including during
re-authentication.

`SoapClient` creates an `aiohttp.ClientSession` when `await client.start()` is
called, when the client or device is entered as an async context manager, or
before its first network request. Sessions created by HNAP are closed by
`await client.close()` or on context-manager exit. You can instead supply an
existing session via `http_client`; caller-supplied sessions remain
caller-owned and are not closed by the SOAP client or device.

Device operations such as `is_playing()`, `play()`, `beep()`, and
`get_clients()` must be awaited. `await device.get_serial_number()` returns the
serial number from `GetDeviceSettings2`, or `None` when the device lacks it or
reports a placeholder such as `"0"`.

`Camera` builds media URLs from the device config (credentials are URL-escaped;
verified on a DCS-935L): `stream_url` is the RTSP H.264 stream
(`rtsp://…:554/play1.sdp`), `mjpeg_url` the HTTP MJPEG stream and
`picture_url` a JPEG snapshot. `http_base_url` has no credentials, for clients
that send HTTP basic auth themselves. Cached device information is retrieved with
`await device.get_info()`.

## Logging

The library logs through the standard `logging` module under the `hnap`
logger and never configures handlers itself. Every message starts with the
device hostname.

- `DEBUG`: each request (method, HTTP status and duration), transport
  failures, logins, rejected sessions and the retry after a new login.
  Request and response bodies, passwords and login keys are never logged.
- `WARNING`: unexpected data in a device response that was skipped.

Errors are raised as exceptions (`AuthenticationError`, `MethodCallError`,
`SessionRejectedError`, or `aiohttp`/`TimeoutError` transport errors) rather
than logged, so the caller decides how to report them. To see the trace:

```python
import logging

logging.basicConfig(level=logging.INFO)
logging.getLogger("hnap").setLevel(logging.DEBUG)
```

## Command-line interface

The `hnap` command requires a hostname and password (or `HNAP_PASSWORD`) and
provides three subcommands:

```console
hnap --hostname 192.0.2.10 --password secret inspect
hnap --hostname 192.0.2.10 --password secret monitor --seconds 10
hnap --hostname 192.0.2.10 --password secret call GetDeviceSettings --param Module 1
```

`inspect` reports the device's module types and settings. `monitor` calls
`IsDeviceReady` immediately and repeats every 30 seconds by default; use
`--seconds` to change the interval. `call` invokes a raw SOAP action and accepts
repeated `--param NAME VALUE` arguments. Add `-v` before the subcommand
(`hnap -v --hostname ... inspect`) to print the debug log described in
[Logging](#logging).

### Report an unsupported device

`python -m hnap.inspect` collects what is needed to add support for a new
device type, as a JSON report you can attach to an issue:

```console
python -m hnap.inspect 192.0.2.10 -o report.json
python -m hnap.inspect 192.0.2.10 --username admin --pin 123456 -o report.json
```

The password (often the PIN printed on the device label) can also be given in
`HNAP_PASSWORD`; otherwise it is asked for. The tool:

- asks for `GetDeviceSettings` without logging in (what discovery sees), then
  logs in and reads
  `GetDeviceSettings` and each module's `GetModuleSOAPActions`;
- calls every **read-only** action the device lists (names starting with `Get`
  or `Is`), first with the module ID and then without parameters. Other
  actions (`Set*`, `Reboot`, …) are listed but never called, so nothing on the
  device changes;
- redacts the report: values of secret-looking fields (passwords, keys, PIN,
  SSID, serial, user names), the last three octets of MAC addresses, public IP
  addresses and the hostname you passed. Review it before sharing anyway.
  `--no-redact` keeps everything, for your own use only.

Progress goes to stderr; the report goes to stdout unless `-o` is given.

Run it once the device has fully started: some devices (a DCS-935L camera, for
example) answer HNAP about two minutes before their other services, and calls
made earlier come back as unexpected responses.

**Useful links**

  * [Product page](https://eu.dlink.com/es/es/products/dch-s220-mydlink-home-siren)
  * [REST API in NodeJS](https://github.com/mtflud/DCH-S220-Web-Control)
  * https://github.com/waffelheld/dlink-device-tracker
  * https://github.com/bikerp/dsp-w215-hnap
  * https://github.com/postlund/dlink_hnap
  * API for smart plugs: https://github.com/bikerp/dsp-w215-hnap/blob/master/js/soapclient.js
