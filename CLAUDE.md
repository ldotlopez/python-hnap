# CLAUDE.md

## Build, checks, and tests

- Install dependencies with `uv sync`; build the distributable with `uv build`.
- Run the configured formatting and lint hooks with `uv run pre-commit run --all-files`. The hooks include Black, isort, pyupgrade, and common file-format checks.
- Run tests with `uv run python -m unittest discover -s tests`; run one test file by adding `-p 'test_device_factory.py'`. CI (`.github/workflows/ci.yml`) runs the same command.
- Releases happen by pushing a `v*` tag matching `[project].version` (`.github/workflows/release.yml` publishes to PyPI, then creates the GitHub release).
- The package requires Python 3.11 or newer, as specified in `pyproject.toml`.
- Do not run tests or builds unless the user asks. Ask the user before preparing a new release.

## Scope of requests

- “Evaluate” and “plan” requests are for analysis or proposals, not code changes. Only edit code when the user explicitly asks for implementation.

## Architecture

- `hnap/soapclient.py` is the protocol layer. `SoapClient` builds HNAP SOAP XML requests, sends them over HTTP with `aiohttp`, parses XML responses with `xmltodict`, performs the two-stage HNAP login, and discovers device information and available actions.
- `hnap/devices.py` builds the higher-level device API on top of `SoapClient`. `Device` delegates calls to the client and adds the module ID; specialized classes expose operations for cameras, motion sensors, routers, sirens, and water detectors. `Siren.get_settings()` parses `GetSirenAlarmSettings` into the frozen `SirenSettings` model; `is_playing()` is derived from it. `Camera` only builds media URLs (RTSP `stream_url` on port 554, `mjpeg_url`, `picture_url`, credential-free `http_base_url`): cameras expose no media actions over HNAP. `DeviceFactory(DeviceType, ...)` constructs a known class without discovery; `DeviceFactory(None, ...)` discovers devices over HNAP by their `ModuleTypes`: Audio Renderer (siren), Camera, Environmental Sensor (water detector, DCH-S160) and Motion Sensor. Discover by module type only, never by guessing from the action list. `Water.is_active()` raises `MethodCallError` on any `IsWater` other than `true`/`false`: a leak sensor must never read "dry" by default. Water support is experimental, from a published DCH-S160 dump, not yet confirmed on hardware.
- `hnap/config.py` defines immutable `DeviceConfig` connection settings. It is the single connection-settings input to device construction and `SoapClient`.
- `hnap/helpers.py` contains the `auth_required` decorator used by protected device and client operations to authenticate an expired or unauthenticated session before proceeding.
- `hnap/cli.py` is the command-line entry point: it can display device/action information or invoke a raw SOAP action. `hnap/__main__.py` enables `python -m hnap`; the installed `hnap` command is declared in `pyproject.toml`.
- `hnap/inspect.py` is a separate entry point (`python -m hnap.inspect HOST`) that builds a shareable JSON report from a device we do not own, to add new device types. It calls only read-only actions (`Get*`/`Is*`), never others, and redacts secrets, MAC suffixes, public IPs and the hostname unless `--no-redact`. Keep its pure helpers (`parse_response`, `plan_actions`, `redact`) free of I/O; `collect()` takes a `SoapClient` so tests pass a fake. Do not import it from `hnap/__init__.py` (it would trigger a runpy warning under `-m`).
- `hnap/const.py` centralizes default module ID, port, timeout, session lifetime, and username. The package exports its public client, device classes, and exceptions from `hnap/__init__.py`.

## Conventions specific to this project

- Keep protocol concerns in `SoapClient` and device-specific behavior in `Device` subclasses; use the shared `call` path rather than duplicating HTTP/SOAP handling in a device class.
- Use `auth_required` for operations that require an authenticated device session. `SoapClient` tracks authentication lifetime and owns the login exchange (serialized by a lock). When the device answers `ERROR` to an authenticated call, or replies with a `LoginResponse` challenge instead of the expected response (DCS-935L after dropping a session), `SoapClient.call` invalidates the login and raises `SessionRejectedError`; the outermost `auth_required` call logs in again and retries once (nested decorated calls pass through). This is not a transport retry: the device refused the request.
- Prefer an explicit `DeviceType` when known to avoid a discovery request. Use `None` only when device-type discovery is intended. Device actions are not automatically retried after transport loss because their completion may be ambiguous.
- Device SOAP operations use HNAP action names and response keys as provided by the device. When changing these, preserve the expected response/result handling and verify against device behavior where possible.
- Logging: use the module `_LOGGER` (under the `hnap` logger), start each message with the device hostname, and keep request/login/retry traces at DEBUG and skipped unexpected data at WARNING. Never log request or response bodies, passwords or login keys. Raise errors to the caller instead of logging them; the library never configures handlers (only the CLI does, with `-v` for DEBUG).
- Use the existing Black formatting and isort's Black profile; the pre-commit configuration is the source of truth for these checks.
