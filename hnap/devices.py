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

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from urllib.parse import quote

import aiohttp

from .config import DeviceConfig
from .const import DEFAULT_MODULE_ID
from .helpers import auth_required
from .soapclient import MethodCallError, SoapClient


class DeviceType(Enum):
    CAMERA = "camera"
    MOTION = "motion"
    ROUTER = "router"
    SIREN = "siren"
    WATER = "water"


class Device:
    MODULE_TYPE: str
    DEVICE_TYPE: DeviceType | None = None

    def __init__(
        self,
        config: DeviceConfig,
        *,
        soap_client: SoapClient | None = None,
        http_client: aiohttp.ClientSession | None = None,
        module_id=DEFAULT_MODULE_ID,
    ):
        if not isinstance(config, DeviceConfig):
            raise TypeError("config must be a DeviceConfig")
        if (
            soap_client is not None
            and http_client is not None
            and soap_client.http_client is not http_client
        ):
            raise ValueError("soap_client and http_client must use the same client")

        self.config = config
        self.soap_client = (
            soap_client
            if soap_client is not None
            else SoapClient(config, http_client=http_client)
        )
        self.module_id = module_id
        self.device_type = self.DEVICE_TYPE
        self._info = None

    async def get_info(self):
        if self._info is None:
            self._info = await self.soap_client.device_info()
        return self._info

    @auth_required
    async def call(self, *args, **kwargs):
        kwargs["ModuleID"] = self.module_id
        return await self.soap_client.call(*args, **kwargs)

    async def is_authenticated(self):
        return await self.soap_client.is_authenticated()

    async def authenticate(self, force: bool = False):
        return await self.soap_client.authenticate(force=force)

    @auth_required
    async def get_serial_number(self) -> str | None:
        """Return the serial number from GetDeviceSettings2, if the device has it.

        Devices without the action (or that refuse it), and placeholder values
        such as "0", return None, so callers can treat it as optional.
        """
        try:
            response = await self.soap_client.call("GetDeviceSettings2")
        except MethodCallError:
            return None
        serial = (response.get("SerialNumber") or "").strip()
        # Some devices (DCH-S220, DCS-935L) report a placeholder "0".
        return serial if serial.strip("0") else None

    @auth_required
    async def reboot(self):
        """Restart the device with the HNAP Reboot action.

        The device forgets its login when it restarts, so the next protected
        call logs in again instead of being rejected first.
        """
        response = await self.soap_client.call("Reboot")
        self.soap_client.invalidate_authentication()
        return response

    @property
    def http_client(self):
        return self.soap_client.http_client

    async def close(self):
        await self.soap_client.close()

    async def __aenter__(self):
        await self.soap_client.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.close()


class Camera(Device):
    MODULE_TYPE = "Camera"
    DEVICE_TYPE = DeviceType.CAMERA
    DEFAULT_SCHEMA = "http://"
    DEFAULT_RTSP_PORT = 554
    DEFAULT_STREAM_PATH = "/play1.sdp"
    DEFAULT_MJPEG_PATH = "/video/mjpg.cgi"
    DEFAULT_PICTURE_PATH = "/image/jpeg.cgi"

    @property
    def _credentials(self):
        username = quote(self.soap_client.username.lower(), safe="")
        password = quote(self.soap_client.password, safe="")
        return f"{username}:{password}@"

    @property
    def http_base_url(self):
        """Camera web server URL without credentials (use HTTP basic auth)."""
        return f"http://{self.soap_client.hostname}:{self.soap_client.port}"

    @property
    def stream_url(self):
        """RTSP H.264 stream (DCS-935L: 1280x720 with AAC audio)."""
        return (
            f"rtsp://{self._credentials}{self.soap_client.hostname}:"
            f"{self.DEFAULT_RTSP_PORT}{self.DEFAULT_STREAM_PATH}"
        )

    @property
    def mjpeg_url(self):
        """HTTP MJPEG stream, with credentials in the URL."""
        return (
            f"{self.DEFAULT_SCHEMA}{self._credentials}{self.soap_client.hostname}:"
            f"{self.soap_client.port}{self.DEFAULT_MJPEG_PATH}"
        )

    @property
    def picture_url(self):
        """HTTP JPEG snapshot, with credentials in the URL."""
        return (
            f"{self.DEFAULT_SCHEMA}{self._credentials}{self.soap_client.hostname}:"
            f"{self.soap_client.port}{self.DEFAULT_PICTURE_PATH}"
        )


class Motion(Device):
    MODULE_TYPE = "Motion Sensor"
    DEVICE_TYPE = DeviceType.MOTION

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._backoff = None

    async def get_backoff(self):
        if self._backoff is None:
            response = await self.call("GetMotionDetectorSettings")
            try:
                self._backoff = int(response["Backoff"])
            except (KeyError, ValueError, TypeError):
                return 30
        return self._backoff

    @auth_required
    async def get_latest_detection(self):
        response = await self.call("GetLatestDetection")
        return datetime.fromtimestamp(float(response["LatestDetectTime"]))

    @auth_required
    async def is_active(self):
        difference = (
            datetime.now() - await self.get_latest_detection()
        ).total_seconds()
        return difference <= await self.get_backoff()


class Router(Device):
    DEVICE_TYPE = DeviceType.ROUTER
    MODULE_TYPE = "check-module-types-for-router"

    @auth_required
    async def get_clients(self):
        response = await self.call("GetClientInfo")
        clients = response["ClientInfoLists"]["ClientInfo"]
        return [
            {
                "name": client["DeviceName"],
                "nickName": client["NickName"],
                "is_connected": int(client["Type"] != "OFFLINE"),
                "mac": client["MacAddress"],
            }
            for client in clients
        ]


class SirenSound(Enum):
    EMERGENCY = 1
    FIRE = 2
    AMBULANCE = 3
    POLICE = 4
    DOOR_CHIME = 5
    BEEP = 6

    @classmethod
    def fromstring(cls, value):
        value = value.upper()
        for separator in ("-", " ", "."):
            value = value.replace(separator, "_")
        return getattr(cls, value)


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sound_or_none(value):
    try:
        return SirenSound(int(value))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class SirenSettings:
    """State and configured defaults from ``GetSirenAlarmSettings``.

    ``default_sound``, ``volume`` (0-100) and ``duration`` (seconds) are what
    the device is configured to play; ``None`` when the device omits them.
    """

    is_sounding: bool
    enabled: bool
    default_sound: SirenSound | None
    volume: int | None
    duration: int | None
    supported_sounds: tuple[SirenSound, ...]

    @classmethod
    def from_response(cls, response):
        supported = (response.get("SupportedSound") or {}).get("int", [])
        if not isinstance(supported, list):
            supported = [supported]
        return cls(
            is_sounding=response.get("IsSounding") == "true",
            enabled=response.get("OPStatus", "true") == "true",
            default_sound=_sound_or_none(response.get("DefaultSound")),
            volume=_int_or_none(response.get("Volume")),
            duration=_int_or_none(response.get("Duration")),
            supported_sounds=tuple(
                sound
                for sound in (_sound_or_none(value) for value in supported)
                if sound is not None
            ),
        )


class Siren(Device):
    MODULE_TYPE = "Audio Renderer"
    DEVICE_TYPE = DeviceType.SIREN

    @auth_required
    async def get_settings(self) -> SirenSettings:
        """Read sounding state and configured defaults in one request."""
        return SirenSettings.from_response(await self.call("GetSirenAlarmSettings"))

    @auth_required
    async def is_playing(self):
        return (await self.get_settings()).is_sounding

    @auth_required
    async def play(self, sound=SirenSound.EMERGENCY, volume=100, duration=60):
        response = await self.call(
            "SetSoundPlay",
            SoundType=sound.value,
            Volume=volume,
            Duration=duration,
        )
        if response["SetSoundPlayResult"] != "OK":
            raise MethodCallError(f"Unable to play. Response: {response}")

    async def beep(self, volume=100, duration=1):
        return await self.play(sound=SirenSound.BEEP, duration=duration, volume=volume)

    @auth_required
    async def stop(self):
        response = await self.call("SetAlarmDismissed")
        if response["SetAlarmDismissedResult"] != "OK":
            raise MethodCallError(f"Unable to stop. Response: {response}")


_WATER_STATES = {"true": True, "false": False}


def parse_water_state(response) -> bool:
    """Return whether ``GetWaterDetectorState`` reports water.

    Anything but ``IsWater`` ``true`` or ``false`` raises ``MethodCallError``:
    a leak sensor must not read "dry" when its answer is not understood.
    """
    value = response.get("IsWater") if isinstance(response, dict) else None
    if not isinstance(value, str) or value.lower() not in _WATER_STATES:
        raise MethodCallError(f"Unexpected water detector state: IsWater={value!r}")
    return _WATER_STATES[value.lower()]


class Water(Device):
    """Water leak detector (DCH-S160; experimental, not tested on hardware)."""

    MODULE_TYPE = "Environmental Sensor"
    DEVICE_TYPE = DeviceType.WATER

    @auth_required
    async def is_active(self) -> bool:
        return parse_water_state(await self.call("GetWaterDetectorState"))


_DEVICE_CLASSES = {
    DeviceType.CAMERA: Camera,
    DeviceType.MOTION: Motion,
    DeviceType.ROUTER: Router,
    DeviceType.SIREN: Siren,
    DeviceType.WATER: Water,
}

_DISCOVERY_TYPES = {
    "Audio Renderer": DeviceType.SIREN,
    "Camera": DeviceType.CAMERA,
    "Environmental Sensor": DeviceType.WATER,
    "Motion Sensor": DeviceType.MOTION,
}


def _resolve_discovered_type(info):
    module_types = info.get("ModuleTypes", [])
    if isinstance(module_types, str):
        module_types = [module_types]
    elif not isinstance(module_types, list):
        raise TypeError(f"Invalid ModuleTypes value: {module_types!r}")

    device_type = next(
        (
            _DISCOVERY_TYPES[module_type]
            for module_type in _DISCOVERY_TYPES
            if module_type in module_types
        ),
        None,
    )
    if device_type is None:
        raise TypeError(f"Unsupported device module types: {module_types!r}")
    return device_type


async def DeviceFactory(
    device_type: DeviceType | None = None,
    *,
    config: DeviceConfig,
    module_id: str = DEFAULT_MODULE_ID,
    http_client=None,
) -> Device:
    """Create a device or discover its type using HNAP."""
    if not isinstance(config, DeviceConfig):
        raise TypeError("config must be a DeviceConfig")
    if device_type is not None and not isinstance(device_type, DeviceType):
        raise TypeError("device_type must be a DeviceType or None")

    soap_client = SoapClient(config, http_client=http_client)
    try:
        info = None
        if device_type is None:
            info = await soap_client.device_info()
            device_type = _resolve_discovered_type(info)
        device = _DEVICE_CLASSES[device_type](
            config, soap_client=soap_client, module_id=module_id
        )
    except BaseException:
        await soap_client.close()
        raise

    device.device_type = device_type
    device._info = info
    return device
