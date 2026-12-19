"""Base device class for LIFX devices."""

from __future__ import annotations

import asyncio
import itertools
import logging
import secrets
import time
import uuid
from collections.abc import Coroutine
from contextlib import aclosing
from dataclasses import InitVar, dataclass, field
from enum import StrEnum
from math import floor, log10
from typing import TYPE_CHECKING, Any, ClassVar, Generic, Literal, TypeVar, cast

from lifx.const import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_REQUEST_TIMEOUT,
    DISCOVERY_TIMEOUT,
    LIFX_GROUP_NAMESPACE,
    LIFX_LOCATION_NAMESPACE,
    LIFX_UDP_PORT,
    UNKNOWN_RANGE_MAX_KELVIN,
    UNKNOWN_RANGE_MIN_KELVIN,
)
from lifx.devices.probe import is_known_product, resolve_product_info
from lifx.exceptions import (
    LifxDeviceNotFoundError,
    LifxError,
    LifxTimeoutError,
    LifxUnsupportedCommandError,
)
from lifx.network import device_gate
from lifx.network.address import validate_address, validate_port
from lifx.network.connection import DeviceConnection
from lifx.products.registry import ProductInfo, get_product
from lifx.protocol import packets
from lifx.protocol.base import Packet
from lifx.protocol.models import (
    MAC_OFFSET_FIRMWARE_MAJOR,
    MAC_OFFSET_FIRMWARE_MIN_MINOR,
    Serial,
    mac_candidates_for_serial,
)
from lifx.protocol.protocol_types import ThreadRoutingRole

if TYPE_CHECKING:
    from typing import Self

    from lifx.devices import (
        CeilingLight,
        HevLight,
        InfraredLight,
        Light,
        MatrixLight,
        MultiZoneLight,
    )

_LOGGER = logging.getLogger(__name__)


def _validate_device_endpoint(ip: str, port: int, *, class_name: str) -> None:
    """Validate a device endpoint, noting a non-standard port at DEBUG.

    The port note is diagnostic context, not a defect report: the caller
    chose the port, and the only routine reason to use one other than
    :data:`~lifx.const.LIFX_UDP_PORT` is an emulator. Logging it at DEBUG is
    what lets every construction site call this unconditionally, because a
    duplicate line in an opt-in trace is cheaper than a suppression flag
    threaded through every device constructor.
    """
    validate_address(ip)
    validate_port(port)

    if port != LIFX_UDP_PORT:
        _LOGGER.debug(
            {
                "class": class_name,
                "action": "non_standard_port",
                "port": port,
                "default_port": LIFX_UDP_PORT,
            }
        )


def _warn_unanswered_port(ip: str, port: int) -> None:
    """Point at a non-standard port when a serial lookup gets no answer.

    The construction-time port note is DEBUG because the caller chose the
    port. A serial-less from_ip() or connect() that hears nothing never
    constructs a device, though, and a wrong port is then the likeliest cause,
    so this case is worth a WARNING.
    """
    if port != LIFX_UDP_PORT:
        _LOGGER.warning(
            {
                "action": "no_response_on_non_standard_port",
                "ip": ip,
                "port": port,
                "default_port": LIFX_UDP_PORT,
            }
        )


class Connectivity(StrEnum):
    """How a device's radio reaches the network.

    A LIFX device operates in either WiFi or Thread mode. Changing between
    them requires a firmware crossgrade, so the value is invariant for a
    given device rather than a per-request transport choice.

    The enum is a ``StrEnum``, so existing comparisons such as
    ``device.connectivity == "thread"`` continue to hold and ``str()``
    renders the bare value.
    """

    WIFI = "wifi"
    THREAD = "thread"


@dataclass
class DeviceVersion:
    """Device version information.

    Attributes:
        vendor: Vendor ID (typically 1 for LIFX)
        product: Product ID (identifies specific device model)
    """

    vendor: int
    product: int


@dataclass
class DeviceInfo:
    """Device runtime information.

    Attributes:
        time: Current device time (nanoseconds since epoch)
        uptime: Time since last power on (nanoseconds)
        downtime: Time device was powered off (nanoseconds)
    """

    time: int
    uptime: int
    downtime: int


@dataclass
class WifiInfo:
    """Device WiFi module information.

    Attributes:
        signal: WiFi signal strength, or None when the signal was not fetched
        host_firmware: Init-only firmware version used to determine whether
            RSSI is reported in dB or dBm. It is not retained on the instance:
            :class:`DeviceState` already carries the host firmware. It has no
            default: an InitVar default stays bound as a class attribute, which
            would leave ``wifi_info.host_firmware`` silently resolving to None
            instead of raising, and would make ``dataclasses.replace()`` copy
            that None back in and blank ``rssi_unit``.
        rssi: WiFi RSSI derived from signal, or None when signal is None
        rssi_unit: Unit reported by the firmware (``dB`` or ``dBm``)
    """

    signal: float | None
    host_firmware: InitVar[FirmwareInfo | None]
    rssi: int | None = field(init=False)
    rssi_unit: Literal["dB", "dBm"] | None = field(init=False)

    #: Firmware through 2.77 reports signal strength in dB. Later firmware
    #: reports dBm. Keep this protocol quirk with the value object that exposes
    #: the converted RSSI instead of requiring every consumer to reimplement it.
    _RSSI_DB_FW_BOUNDARY: ClassVar[tuple[int, int]] = (2, 77)

    def __post_init__(self, host_firmware: FirmwareInfo | None) -> None:
        """Calculate RSSI from signal and classify the RSSI unit."""
        if self.signal is None:
            # Signal was never fetched, so there is no RSSI to derive.
            self.rssi = None
        elif self.signal > 0:
            self.rssi = int(floor(10 * log10(self.signal) + 0.5))
        else:
            # Minimum RSSI value if signal is ever less than or equal to zero
            self.rssi = -100

        if host_firmware is None:
            self.rssi_unit = None
        elif (
            host_firmware.version_major,
            host_firmware.version_minor,
        ) <= self._RSSI_DB_FW_BOUNDARY:
            self.rssi_unit = "dB"
        else:
            self.rssi_unit = "dBm"

    @property
    def as_dict(self) -> dict[str, float | int | str | None]:
        """Return WifiInfo as a dict."""
        return {
            "signal": self.signal,
            "rssi": self.rssi,
            "rssi_unit": self.rssi_unit,
        }


@dataclass
class ThreadInfo:
    """Device Thread radio information.

    Flattens the ``ThreadStateInfo`` reply so a consumer reads the numbers
    directly rather than walking the nested link-health structure. The link
    health describes the device's link to its next hop toward the Thread
    leader, not necessarily to its parent or to the border router.

    Attributes:
        rloc: The device's own 16-bit Routing Locator (RLOC16), the
            address the Thread mesh routes to it by. See
            https://openthread.io/guides/thread-primer/ipv6-addressing#routing-locator-rloc
        network_name: Thread network name, decoded from the 16-byte field
        role: The device's routing role in the Thread mesh
        next_hop: RLOC16 of the neighbour the link health
            describes: the device's next hop toward the Thread leader, which
            LIFX note may or may not be the border router
        link_quality_in: Inbound link quality indicator, 0 (unknown) to 3 (best)
        link_quality_out: Outbound link quality indicator, 0 (unknown) to 3
            (best)
        link_margin_db: Link margin above the receiver noise floor, in dB
        rssi: Approximate received signal strength in dBm, derived as
            ``link_margin_db - 100``. LIFX advise that this approximation is
            close enough to compare with :attr:`WifiInfo.rssi`; the protocol
            specification itself does not define it
        rssi_unit: Always ``dBm``
    """

    rloc: int
    network_name: str
    role: ThreadRoutingRole
    next_hop: int
    link_quality_in: int
    link_quality_out: int
    link_margin_db: int
    rssi: int = field(init=False)
    rssi_unit: Literal["dBm"] = field(init=False, default="dBm")

    #: Offset LIFX quote between Thread link margin and an RSSI-like reading.
    _RSSI_OFFSET_DB: ClassVar[int] = 100

    def __post_init__(self) -> None:
        """Derive the approximate RSSI from the link margin."""
        self.rssi = self.link_margin_db - self._RSSI_OFFSET_DB

    @property
    def as_dict(self) -> dict[str, Any]:
        """Return as dictionary for serialisation."""
        return {
            "rloc": self.rloc,
            "network_name": self.network_name,
            "role": self.role.name,
            "next_hop": self.next_hop,
            "link_quality_in": self.link_quality_in,
            "link_quality_out": self.link_quality_out,
            "link_margin_db": self.link_margin_db,
            "rssi": self.rssi,
            "rssi_unit": self.rssi_unit,
        }


@dataclass
class FirmwareInfo:
    """Device firmware version information.

    Attributes:
        build: Firmware build timestamp
        version_major: Major version number
        version_minor: Minor version number
    """

    build: int
    version_major: int
    version_minor: int

    @property
    def as_dict(self) -> dict[str, int]:
        """Return firmware info as dict."""
        return {
            "version_major": self.version_major,
            "version_minor": self.version_minor,
        }


@dataclass
class CollectionInfo:
    """Device location and group collection information.

    Attributes:
        uuid: Collection UUID (16 hexadecimal characters)
        label: Collection label (up to 32 characters)
        updated_at: Timestamp when group was last updated (nanoseconds)
    """

    uuid: str
    label: str
    updated_at: int

    @property
    def as_dict(self) -> dict[str, str | int]:
        """Return group info as dict."""
        return {"uuid": self.uuid, "label": self.label, "updated_at": self.updated_at}


@dataclass
class DeviceCapabilities:
    """Device capabilities from product registry.

    Attributes:
        has_color: Supports color control
        has_multizone: Supports multizone control (strips, beams)
        has_chain: Supports chaining (tiles)
        has_matrix: Supports 2D matrix control (tiles, candle, path)
        has_infrared: Supports infrared LED
        has_hev: Supports HEV (High Energy Visible) cleaning cycles
        has_extended_multizone: Supports extended multizone protocol
        kelvin_min: Minimum color temperature (Kelvin)
        kelvin_max: Maximum color temperature (Kelvin)
    """

    has_color: bool
    has_multizone: bool
    has_chain: bool
    has_matrix: bool
    has_infrared: bool
    has_hev: bool
    has_extended_multizone: bool
    kelvin_min: int | None
    kelvin_max: int | None

    @property
    def has_variable_color_temp(self) -> bool:
        """Check if device supports variable color temperature."""
        return (
            self.kelvin_min is not None
            and self.kelvin_max is not None
            and self.kelvin_min != self.kelvin_max
        )

    @property
    def as_dict(self) -> dict[str, bool | int]:
        """Return DeviceCapabilities as a dict."""
        return {
            "has_color": self.has_color,
            "has_multizone": self.has_multizone,
            "has_extended_multizone": self.has_extended_multizone,
            "has_chain": self.has_chain,
            "has_matrix": self.has_matrix,
            "has_infrared": self.has_infrared,
            "has_hev": self.has_hev,
            "has_variable_color_temp": self.has_variable_color_temp,
            "kelvin_max": (
                self.kelvin_max
                if self.kelvin_max is not None
                else UNKNOWN_RANGE_MAX_KELVIN
            ),
            "kelvin_min": (
                self.kelvin_min
                if self.kelvin_min is not None
                else UNKNOWN_RANGE_MIN_KELVIN
            ),
        }


@dataclass
class DeviceState:
    """Base device state.

    Attributes:
        model: Friendly product name (e.g., "LIFX A19")
        label: Device label (user-assigned name)
        serial: Device serial number (6 bytes)
        mac_address: Device MAC address (formatted string)
        capabilities: Device capabilities from product registry
        power: Power level (0 = off, 65535 = on)
        host_firmware: Host firmware version
        wifi_firmware: WiFi firmware version
        location: Location tuple (UUID bytes, label, updated_at)
        group: Group tuple (UUID bytes, label, updated_at)
        last_updated: Timestamp of last state refresh
        wifi_info: WiFi signal and RSSI. Signal and RSSI are None unless the
            device was created with ``fetch_wifi_info=True``; ``rssi_unit`` is
            always populated from the host firmware version. Keyword-only with a
            default so adding it stays additive for existing constructors.
        thread_info: Thread mesh information, or None unless the device was
            created with ``fetch_thread_info=True`` (or ``fetch_radio_info=True``
            on a device evidenced as Thread) and answered the query. Keyword-only
            with a default for the same reason.
    """

    model: str
    label: str
    serial: str
    mac_address: str
    capabilities: DeviceCapabilities
    power: int
    host_firmware: FirmwareInfo
    wifi_firmware: FirmwareInfo
    location: CollectionInfo
    group: CollectionInfo
    last_updated: float
    wifi_info: WifiInfo = field(
        kw_only=True,
        default_factory=lambda: WifiInfo(signal=None, host_firmware=None),
    )
    thread_info: ThreadInfo | None = field(kw_only=True, default=None)

    @property
    def as_dict(
        self,
    ) -> dict[
        str,
        str
        | int
        | float
        | dict[str, bool | int]
        | dict[str, str | int]
        | dict[str, float | int | str | None]
        | dict[str, Any]
        | None,
    ]:
        """Return DeviceState as a dictionary."""
        return {
            "model": self.model,
            "label": self.label,
            "serial": self.serial,
            "mac_address": self.mac_address,
            "capabilities": self.capabilities.as_dict,
            "power": self.power,
            "host_firmware": self.host_firmware.as_dict,
            "wifi_firmware": self.wifi_firmware.as_dict,
            "wifi_info": self.wifi_info.as_dict,
            "thread_info": self.thread_info.as_dict if self.thread_info else None,
            "location": self.location.as_dict,
            "group": self.group.as_dict,
            "last_updated": self.last_updated,
        }

    @property
    def is_on(self) -> bool:
        """Check if device is powered on."""
        return self.power > 0

    @property
    def location_name(self) -> str:
        """Get location label."""
        return self.location.label

    @property
    def group_name(self) -> str:
        """Get group label."""
        return self.group.label

    @property
    def age(self) -> float:
        """Get age of state in seconds."""
        return time.time() - self.last_updated

    def is_fresh(self, max_age: float = 5.0) -> bool:
        """Check if state is fresh (recently updated).

        Args:
            max_age: Maximum age in seconds (default: 5.0)

        Returns:
            True if state age is less than max_age
        """
        return self.age < max_age


@dataclass
class _CommonStateRequests:
    """In-flight requests for the state fields every device shares.

    Attributes:
        host_firmware: Host firmware request
        wifi_firmware: WiFi firmware request
        location: Location request
        group: Group request
        wifi_signal: Opt-in WiFi signal request, resolving to None when disabled
        thread_info: Opt-in Thread info request, resolving to None when disabled
        version: Version request, or None when capabilities are already loaded
    """

    host_firmware: asyncio.Task[FirmwareInfo]
    wifi_firmware: asyncio.Task[FirmwareInfo]
    location: asyncio.Task[CollectionInfo]
    group: asyncio.Task[CollectionInfo]
    wifi_signal: asyncio.Task[float | None]
    thread_info: asyncio.Task[ThreadInfo | None]
    version: asyncio.Task[DeviceVersion] | None


@dataclass
class _CommonState:
    """Finished state fields every device shares.

    Attributes:
        model: Friendly product name
        mac_address: Device MAC address
        capabilities: Device capabilities from the product registry
        host_firmware: Host firmware version
        wifi_firmware: WiFi firmware version
        wifi_info: WiFi signal and RSSI
        thread_info: Thread mesh information, or None when not fetched
        location: Device location
        group: Device group
    """

    model: str
    mac_address: str
    capabilities: DeviceCapabilities
    host_firmware: FirmwareInfo
    wifi_firmware: FirmwareInfo
    wifi_info: WifiInfo
    thread_info: ThreadInfo | None
    location: CollectionInfo
    group: CollectionInfo


# TypeVar for generic state type, bound to DeviceState
StateT = TypeVar("StateT", bound=DeviceState)

#: Result type of an opt-in telemetry query.
OptionalT = TypeVar("OptionalT")

#: Result type of a single scheduled state request.
_T = TypeVar("_T")


async def _already(value: _T) -> _T:
    """Return a value already in hand, as a schedulable request."""
    return value


#: State packet a Get resolves to once StateUnhandled is ruled out.
_StateT = TypeVar("_StateT", bound=Packet)


class Device(Generic[StateT]):
    """Base class for LIFX devices.

    This class provides common functionality for all LIFX devices:

    - Connection management
    - Basic device queries (label, power, version, info)
    - State caching for reduced network traffic

    Properties return cached values or None if never fetched.
    Use get_*() methods to fetch fresh data from the device.

    Example:
        ```python
        device = Device(serial="d073d5123456", ip="192.168.1.100")

        async with device:
            # Get device label
            label = await device.get_label()
            print(f"Device: {label}")

            # Use cached label value
            if device.label is not None:
                print(f"Cached label: {device.label}")

            # Turn on device
            await device.set_power(True)

            # Get power state
            is_on = await device.get_power()
            if is_on is not None:
                print(f"Power: {'ON' if is_on else 'OFF'}")
        ```
    """

    @staticmethod
    def _raise_if_unhandled(
        response: _StateT | packets.Device.StateUnhandled,
    ) -> _StateT:
        """Raise LifxUnsupportedCommandError if device doesn't support the command.

        Only a capability Get (a ``CapabilityGetPacket``) needs this: its
        result is returned narrowed to its State packet. Any other request
        needs no check, because ``DeviceConnection.request()`` raises
        LifxUnsupportedCommandError itself when the device answers a Set or a
        plain ``GetPacket`` with StateUnhandled.

        Args:
            response: The response from connection.request() for a capability Get

        Returns:
            The response, narrowed to the State packet the Get asked for

        Raises:
            LifxUnsupportedCommandError: If response is StateUnhandled
        """
        if isinstance(response, packets.Device.StateUnhandled):
            raise LifxUnsupportedCommandError(
                f"Device does not support packet type {response.unhandled_type}"
            )
        return response

    def __init__(
        self,
        serial: str,
        ip: str,
        port: int = LIFX_UDP_PORT,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int | None = DEFAULT_MAX_RETRIES,
        *,
        fetch_wifi_info: bool = False,
        fetch_thread_info: bool = False,
        fetch_radio_info: bool = False,
        fetch_ambient_light: bool = False,
        serialized: bool | None = None,
    ) -> None:
        """Initialize device.

        Args:
            serial: Device serial number as 12-digit hex string (e.g., "d073d5123456")
            ip: Device IP address
            port: Device UDP port
            timeout: Overall timeout for network requests in seconds
            max_retries: Maximum number of retransmits per network request
                (default: None, retransmit until the timeout)
            fetch_wifi_info: Query the device for WiFi signal strength whenever
                state is initialized or refreshed. When False (the default),
                ``state.wifi_info`` has None for signal and rssi, but rssi_unit
                is still populated from the host firmware version.
            fetch_thread_info: Query the device for Thread mesh information
                whenever state is initialized or refreshed. Off by default so
                no unrequested packet is sent; ``state.thread_info`` is None
                until enabled. Refused without a packet on a device evidenced
                as WiFi.
            fetch_radio_info: Send whichever radio query matches the device's
                evidenced connectivity at each fetch: the WiFi signal on a WiFi
                device, Thread information on a Thread device, and neither
                while connectivity is still unknown. Off by default.
            fetch_ambient_light: Query the ambient light sensor whenever state is
                initialized or refreshed, leaving ``state.ambient_light`` None
                when False (the default). Only lights expose the sensor, so this
                is ignored by the base ``Device`` class.
            serialized: Whether the device takes one request at a time (host
                firmware major version 1). Leave as None to learn it from the
                device; a known value skips the firmware probe before setup. See
                :attr:`Device.serialized`.

        Raises:
            ValueError: If any parameter is invalid
        """
        # Parse and validate serial number
        try:
            serial_obj = Serial.from_string(serial)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid serial number: {e}") from e

        serial_bytes = serial_obj.value

        # Validate serial number
        # Check for all-zeros (invalid)
        if serial_bytes == b"\x00" * 6:
            raise ValueError("Serial number cannot be all zeros")  # pragma: no cover

        # Check for all-ones/broadcast (invalid for unicast)
        if serial_bytes == b"\xff" * 6:
            raise ValueError(  # pragma: no cover
                "Broadcast serial number not allowed for device connection"
            )

        # Address and port rules stay centralised in lifx.network.address.
        _validate_device_endpoint(ip, port, class_name=type(self).__name__)

        # Store normalized serial as 12-digit hex string
        self.serial = serial_obj.to_string()
        self.ip = ip
        self.port = port
        self._timeout = timeout
        self._max_retries = max_retries
        self._fetch_wifi_info = fetch_wifi_info
        self._fetch_thread_info = fetch_thread_info
        self._fetch_radio_info = fetch_radio_info
        self._fetch_ambient_light = fetch_ambient_light
        self._connectivity: Connectivity = Connectivity.WIFI
        # Set only when discovery metadata (the mDNS TXT record) reported a
        # radio, so an explicit WiFi record can be told apart from the default
        self._connectivity_metadata: Connectivity | None = None

        # Create lightweight connection handle - connection pooling is internal
        self.connection = DeviceConnection(
            serial=self.serial,
            ip=self.ip,
            port=self.port,
            timeout=timeout,
            max_retries=max_retries,
        )

        # A caller that already knows whether the device is serialized (Home
        # Assistant can store it per bulb) skips the firmware probe. A verdict
        # seen in a reply always outranks it.
        if serialized is not None:
            device_gate.set_hint(self.serial, serialized)

        # State storage: Cached values from device
        self._ping_counter = itertools.count()
        self._label: str | None = None
        self._version: DeviceVersion | None = None
        self._host_firmware: FirmwareInfo | None = None
        self._wifi_firmware: FirmwareInfo | None = None
        self._location: CollectionInfo | None = None
        self._group: CollectionInfo | None = None
        self._mac_address: str | None = None
        # (version_major, version_minor) the cached MAC was derived from, so a
        # firmware update across the offset boundary invalidates it.
        self._mac_address_firmware: tuple[int, int] | None = None

        # Product capabilities for device features (populated on first use)
        self._capabilities: ProductInfo | None = None
        # (version_major, version_minor) the capabilities were resolved for, so
        # a firmware update seen by this object re-resolves them. None when a
        # caller set the capabilities directly.
        self._capabilities_firmware: tuple[int, int] | None = None

        # State management (populated by connect() factory or _initialize_state())
        self._state: StateT | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_lock = asyncio.Lock()
        self._is_closed = False

    def _set_connectivity(
        self, value: Connectivity | Literal["wifi", "thread"]
    ) -> None:
        """Set validated discovery connectivity metadata.

        Accepts a :class:`Connectivity` member or its bare string value. This
        is discovery-derived metadata only; a correlated response's frame
        address report supersedes it (see :attr:`connectivity`).
        """
        try:
            self._connectivity = Connectivity(value)
        except ValueError:
            raise ValueError(f"Invalid connectivity value: {value!r}") from None
        self._connectivity_metadata = self._connectivity

    def adopt_cached_metadata(self, source: Device) -> None:
        """Adopt metadata already fetched by a temporary device instance.

        Device factories use a base ``Device`` to identify the correct concrete
        class. This transfers only registry-derived or firmware-keyed metadata,
        which the library treats as read-only; live state and connection
        lifecycle remain owned by the new instance.
        """
        self._version = source._version
        self._host_firmware = source._host_firmware
        self._capabilities = source._capabilities
        self._capabilities_firmware = source._capabilities_firmware
        self._mac_address = source._mac_address
        self._mac_address_firmware = source._mac_address_firmware
        self._connectivity = source._connectivity
        self._connectivity_metadata = source._connectivity_metadata

        # Discovery observes the transport on the temporary device, whose
        # connection is closed before this instance is built. Without this the
        # authoritative frame address report is discarded on every discovery
        # path and connectivity silently falls back to discovery metadata.
        # An unobserved donor never erases an observation already made here.
        self.connection._adopt_thread_connection(source.connection.thread_connection)

    def update_address(self, ip: str, port: int = LIFX_UDP_PORT) -> bool:
        """Follow this device to a new IP address or port.

        Call this when you learn from outside the library (a DHCP lease list,
        a router, your own discovery) that the device with this serial now
        lives somewhere else. The same object keeps working: ``ip`` and
        ``port`` change, requests already in flight retransmit to the new
        address, and replies from the old address are ignored from now on.

        A light's Animator, and every writer borrowed from it, moves with
        the device: its next frame goes to the new endpoint over a fresh
        socket, and probes still awaiting an ack from the old endpoint no
        longer gate it.

        Nothing else changes. Cached label, firmware, group, location,
        capabilities, discovery metadata and the device's own transport report
        are kept and nothing is re-read, and no color, power or restore write
        is sent. Discovery calls this for you when it is given this device
        through ``known_devices`` and finds its serial elsewhere; see the
        discovery guide.

        An IPv6 zone change counts as a move. Passing the current address is a
        no-op.

        Args:
            ip: New IPv4 or IPv6 address (IPv6 link-local needs a zone).
            port: New UDP port (default 56700).

        Returns:
            ``True`` if the address changed, ``False`` if it was already
            current.

        Raises:
            ValueError: If the address or port is not a usable device
                endpoint. The device is left unchanged.
        """
        _validate_device_endpoint(ip, port, class_name=type(self).__name__)
        if not self.connection.update_address(ip, port):
            return False
        self.ip = ip
        self.port = port
        self._endpoint_moved()
        return True

    def _endpoint_moved(self) -> None:
        """Tell anything else that sends to this device that it has moved.

        A plain device sends only through its connection, which has already
        followed the move. A light overrides this to move its Animator too.
        """

    @classmethod
    async def from_ip(
        cls,
        ip: str,
        port: int = LIFX_UDP_PORT,
        serial: str | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int | None = DEFAULT_MAX_RETRIES,
        *,
        fetch_wifi_info: bool = False,
        fetch_thread_info: bool = False,
        fetch_radio_info: bool = False,
        fetch_ambient_light: bool = False,
        serialized: bool | None = None,
    ) -> Self:
        """Create and return an instance for the given IP address.

        This is a convenience class method for connecting to a known device
        by IP address. The returned instance can be used as a context manager.

        Args:
            ip: IP address of the device
            port: Port number (default LIFX_UDP_PORT)
            serial: Serial number as 12-digit hex string
            timeout: Request timeout for this device instance
            max_retries: Maximum number of retry attempts
            fetch_wifi_info: Query WiFi signal strength during state initialization
            fetch_thread_info: Query Thread mesh information during state
                initialization
            fetch_radio_info: Query whichever radio matches the device's
                evidenced connectivity during state initialization
            fetch_ambient_light: Query the ambient light sensor during state
                initialization (lights only)
            serialized: Whether the device takes one request at a time (host
                firmware major version 1). Leave as None to learn it from the
                device; a known value skips the firmware probe before setup. See
                :attr:`Device.serialized`.

        Returns:
            Device instance ready to use with async context manager

        Example:
            ```python
            async with await Device.from_ip(ip="192.168.1.100") as device:
                label = await device.get_label()
            ```
        """
        # Reject an unusable endpoint before the serial-less leg below builds
        # a DeviceConnection directly; the advisory belongs to construction.
        validate_address(ip)
        validate_port(port)

        if serial is None:
            temp_conn = DeviceConnection(
                serial="000000000000",
                ip=ip,
                port=port,
                timeout=timeout,
                max_retries=max_retries,
            )
            try:
                response = await temp_conn.request(
                    packets.Device.GetService(), timeout=timeout
                )
                if not response:
                    # Nothing answered, so the port is worth naming. A device
                    # that answered without a usable serial is not a port
                    # problem and raises below without the hint.
                    _warn_unanswered_port(ip, port)
                elif isinstance(response, packets.Device.StateService):
                    if temp_conn.serial and temp_conn.serial != "000000000000":
                        return cls(
                            serial=temp_conn.serial,
                            ip=ip,
                            port=port,
                            timeout=timeout,
                            max_retries=max_retries,
                            fetch_wifi_info=fetch_wifi_info,
                            fetch_thread_info=fetch_thread_info,
                            fetch_radio_info=fetch_radio_info,
                            fetch_ambient_light=fetch_ambient_light,
                            serialized=serialized,
                        )
                else:
                    # The device answered, just not with StateService, so the
                    # port is not the problem. Named the same way as connect().
                    raise LifxDeviceNotFoundError(
                        f"Unexpected response to GetService: {type(response).__name__}"
                    )
            except LifxTimeoutError:
                _warn_unanswered_port(ip, port)
                raise
            finally:
                # Always close the temporary connection to prevent resource leaks
                await temp_conn.close()
        else:
            return cls(
                serial=serial,
                ip=ip,
                port=port,
                timeout=timeout,
                max_retries=max_retries,
                fetch_wifi_info=fetch_wifi_info,
                fetch_thread_info=fetch_thread_info,
                fetch_radio_info=fetch_radio_info,
                fetch_ambient_light=fetch_ambient_light,
                serialized=serialized,
            )

        raise LifxDeviceNotFoundError()

    @classmethod
    async def connect(
        cls,
        ip: str,
        serial: str | None = None,
        port: int = LIFX_UDP_PORT,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int | None = DEFAULT_MAX_RETRIES,
        *,
        fetch_wifi_info: bool = False,
        fetch_thread_info: bool = False,
        fetch_radio_info: bool = False,
        fetch_ambient_light: bool = False,
        serialized: bool | None = None,
    ) -> Light | HevLight | InfraredLight | MultiZoneLight | MatrixLight | CeilingLight:
        """Create a device instance with the correct type for the given IP.

        This factory method queries the device to determine its product type
        and returns the appropriate subclass (Light, MatrixLight, etc.).

        State is NOT initialized on return. Use ``async with`` to enter the
        context manager, which calls ``__aenter__()`` → ``_initialize_state()``
        and guarantees that ``device.state`` is non-None.

        Args:
            ip: IP address of the device
            serial: Optional serial number (12-digit hex, with or without colons).
                    If None, queries device to get serial.
            port: Port number (default LIFX_UDP_PORT)
            timeout: Request timeout for this device instance
            max_retries: Maximum number of retry attempts
            fetch_wifi_info: Query WiFi signal strength during state initialization
            fetch_thread_info: Query Thread mesh information during state
                initialization
            fetch_radio_info: Query whichever radio matches the device's
                evidenced connectivity during state initialization
            fetch_ambient_light: Query the ambient light sensor during state
                initialization (lights only)
            serialized: Whether the device takes one request at a time (host
                firmware major version 1). Leave as None to learn it from the
                device; a known value skips the firmware probe before setup. See
                :attr:`Device.serialized`.

        Returns:
            Device instance of the correct subclass, ready to use with
            ``async with`` for state initialization and automatic cleanup.

        Raises:
            LifxDeviceNotFoundError: If device cannot be found or contacted
            LifxTimeoutError: If device does not respond
            ValueError: If serial format is invalid

        Example:
            ```python
            # Connect by IP (serial auto-detected)
            device = await Device.connect(ip="192.168.1.100")
            async with device:
                # State is initialized here by __aenter__()
                print(f"{device.state.model}: {device.state.label}")
                if device.state.is_on:
                    print("Device is on")

            # Connect with known serial
            device = await Device.connect(ip="192.168.1.100", serial="d073d5123456")
            async with device:
                await device.set_power(True)
            ```
        """
        # Validate before Step 1. The serial-less leg below builds a
        # DeviceConnection directly and never reaches Device.__init__, so
        # without this call an unusable address would cost a full silent
        # request timeout here.
        validate_address(ip)
        validate_port(port)

        # Step 1: Get serial if not provided
        if serial is None:
            temp_conn = DeviceConnection(
                serial="000000000000",
                ip=ip,
                port=port,
                timeout=timeout,
                max_retries=max_retries,
            )
            try:
                response = await temp_conn.request(
                    packets.Device.GetService(), timeout=timeout
                )
                if response and isinstance(response, packets.Device.StateService):
                    if temp_conn.serial and temp_conn.serial != "000000000000":
                        serial = temp_conn.serial
                    else:
                        raise LifxDeviceNotFoundError(
                            "Could not determine device serial"
                        )
                elif not response:
                    # Nothing answered, so the port is worth naming
                    _warn_unanswered_port(ip, port)
                    raise LifxDeviceNotFoundError("No response from device")
                else:
                    # The device answered, just not with StateService, so the
                    # port is not the problem
                    raise LifxDeviceNotFoundError(
                        f"Unexpected response to GetService: {type(response).__name__}"
                    )
            except LifxTimeoutError:
                _warn_unanswered_port(ip, port)
                raise
            finally:
                await temp_conn.close()

        # Step 2: Normalize serial (accept with or without colons)
        serial = serial.replace(":", "")

        # Step 3: Create temporary device to get product info
        temp_device = cls(
            serial=serial,
            ip=ip,
            port=port,
            timeout=timeout,
            max_retries=max_retries,
            serialized=serialized,
        )

        try:
            # Get version to determine product
            version = await temp_device.get_version()
            product_info = await resolve_product_info(
                temp_device.connection, version.product
            )

            # Step 4: Determine correct device class based on capabilities
            from lifx.devices.detection import (
                get_device_class_for_product,
            )

            device_class = get_device_class_for_product(version.product, product_info)

            # Step 5: Create instance of correct device class
            device = device_class(
                serial=serial,
                ip=ip,
                port=port,
                timeout=timeout,
                max_retries=max_retries,
                fetch_wifi_info=fetch_wifi_info,
                fetch_thread_info=fetch_thread_info,
                fetch_radio_info=fetch_radio_info,
                fetch_ambient_light=fetch_ambient_light,
                serialized=serialized,
            )

            if not is_known_product(version.product):
                # The probe already ran; do not repeat it on first use
                device._capabilities = product_info

            # Type system note: device._state is guaranteed non-None after
            # _initialize_state().
            # Each subclass overrides _state to be non-optional
            return device

        finally:
            # Clean up temporary device
            await temp_device.connection.close()

    async def __aenter__(self) -> Self:
        """Enter async context manager."""
        await self._initialize_state()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit async context manager and close connection."""
        # Close device (cancels refresh tasks and connection)
        await self.close()

    async def _setup(self) -> None:
        """Populate device capabilities, state and metadata."""
        await self._ensure_capabilities()
        await asyncio.gather(
            self.get_host_firmware(),
            self.get_wifi_firmware(),
            self.get_label(),
            self.get_location(),
            self.get_group(),
        )

    async def get_mac_address(self) -> str:
        """Calculate and return the MAC address for this device.

        The MAC usually equals the serial. Firmware with
        ``version_major == 3 and version_minor >= 70`` is the exception: its MAC
        is the serial with the final octet incremented by one (wrapping at 256).

        The bound is deliberately narrower than "major version 3" and comes
        from LIFX. Devices on earlier 3.x firmware report a MAC identical to
        their serial -- consistent with LIFX Tiles on 3.50, whose real ARP MAC
        matched the serial while a major-only rule predicted serial + 1.

        The result is memoised against the firmware it was derived from. Because
        the rule now turns on the minor version, an ordinary in-place update
        across the 3.70 boundary changes the correct answer -- so a cache keyed
        on nothing but "already computed" would hand a long-lived caller a MAC
        the device no longer has.
        """
        firmware = (
            self._host_firmware
            if self._host_firmware is not None
            else await self.get_host_firmware()
        )
        firmware_key = (firmware.version_major, firmware.version_minor)

        if self._mac_address is None or self._mac_address_firmware != firmware_key:
            direct_mac, offset_mac = mac_candidates_for_serial(self.serial)
            if (
                firmware.version_major == MAC_OFFSET_FIRMWARE_MAJOR
                and firmware.version_minor >= MAC_OFFSET_FIRMWARE_MIN_MINOR
            ):
                self._mac_address = offset_mac
            else:
                self._mac_address = direct_mac
            self._mac_address_firmware = firmware_key

        return self._mac_address

    def _process_capabilities(
        self, version: DeviceVersion, host_firmware: FirmwareInfo
    ) -> None:
        """Process device capabilities from already-fetched version and firmware data.

        Looks up product info from version.product and resolves it for the
        host firmware: extended multizone is dropped when the firmware predates
        it, and the temperature range follows any firmware upgrade. The result
        is a per-device copy, so the shared registry entry is never modified.
        No-op if capabilities already set.

        Args:
            version: Device version info (vendor, product)
            host_firmware: Host firmware info for firmware-dependent capabilities
        """
        if self._capabilities is not None:
            return

        self._resolve_capabilities(version.product, host_firmware)

    async def _load_capabilities(
        self, version: DeviceVersion, host_firmware: FirmwareInfo
    ) -> None:
        """Load capabilities, probing the device when the registry lacks its product.

        A known product resolves from the registry without any traffic. An
        unknown one is probed (see :mod:`lifx.devices.probe`), so it connects
        as the device class its answers imply. No-op if capabilities are set.

        Args:
            version: Device version info (vendor, product)
            host_firmware: Host firmware info for firmware-dependent capabilities
        """
        if self._capabilities is not None:
            return

        if not is_known_product(version.product):
            self._capabilities = await resolve_product_info(
                self.connection, version.product
            )
            self._capabilities_firmware = (
                host_firmware.version_major,
                host_firmware.version_minor,
            )
            return

        self._process_capabilities(version, host_firmware)

    def _resolve_capabilities(self, product: int, host_firmware: FirmwareInfo) -> None:
        """Resolve the registry entry for a product on the given host firmware.

        Always starts from the shared registry entry, never from a previously
        resolved copy, so the result is the same whichever firmware was seen
        first.

        Args:
            product: Product ID from the device version
            host_firmware: Host firmware the device runs
        """
        firmware_version = (
            host_firmware.version_major << 16
        ) | host_firmware.version_minor
        self._capabilities = get_product(product).for_firmware(firmware_version)
        self._capabilities_firmware = (
            host_firmware.version_major,
            host_firmware.version_minor,
        )

    async def _ensure_capabilities(self) -> None:
        """Ensure device capabilities are populated.

        This fetches the device version and firmware to determine product capabilities.
        If the device claims extended_multizone support but firmware is too old,
        the capability is removed, and the temperature range follows the firmware.

        Called automatically when entering context manager, but can be called manually.
        """
        if self._capabilities is not None:  # pragma: no cover
            return

        # Get device version to determine product ID
        version = await self.get_version()
        host_firmware = await self.get_host_firmware()
        await self._load_capabilities(version, host_firmware)

    async def ensure_capabilities(self) -> None:
        """Ensure device capabilities are populated.

        Fetches device version and firmware to determine product capabilities.
        This is a no-op if capabilities have already been loaded (e.g. via
        the async context manager).
        """
        await self._ensure_capabilities()

    @property
    def is_unknown_product(self) -> bool:
        """Whether the product registry lacks this device's product.

        True for a product newer than the bundled registry. Its capabilities
        are inferred by probing the device and are named
        ``Unknown product <id>``. False for a known product and before
        capabilities have loaded.
        """
        return self._capabilities is not None and not is_known_product(
            self._capabilities.pid
        )

    @property
    def capabilities(self) -> ProductInfo | None:
        """Get device product capabilities.

        Returns product information including supported features like:

        - color, infrared, multizone, extended_multizone
        - matrix (for tiles), chain, relays, buttons, hev
        - temperature_range

        Capabilities are automatically loaded when using device as context manager.

        Returns:
            ProductInfo if capabilities have been loaded, None otherwise.

        Example:
            ```python
            async with device:
                if device.capabilities and device.capabilities.has_multizone:
                    print("Device supports multizone")
                if device.capabilities and device.capabilities.has_extended_multizone:
                    print("Device supports extended multizone")
            ```
        """
        return self._capabilities

    async def get_label(self) -> str:
        """Get device label/name.

        Always fetches from device. Use the `label` property to access stored value.

        Returns:
            Device label as string (max 32 bytes UTF-8)

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            label = await device.get_label()
            print(f"Device name: {label}")

            # Or use cached value
            if device.label:
                print(f"Cached label: {device.label}")
            ```
        """
        # Request automatically unpacks and decodes label
        state = await self.connection.request(packets.Device.GetLabel())

        # Store label
        label_value = state.label
        self._label = label_value
        # Update state if it exists
        if self._state is not None:
            self._state.label = label_value
            self._state.last_updated = time.time()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_label",
                "action": "query",
                "reply": {"label": label_value},
            }
        )
        return label_value

    async def set_label(self, label: str) -> None:
        """Set device label/name.

        Args:
            label: New device label (max 32 bytes UTF-8)

        Raises:
            ValueError: If label is too long
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            # Set label
            await device.set_label("Living Room Light")
            ```
        """
        # Encode and pad to 32 bytes
        label_bytes = label.encode("utf-8")
        if len(label_bytes) > 32:
            raise ValueError(f"Label too long: {len(label_bytes)} bytes (max 32)")

        # Pad with zeros
        label_bytes = label_bytes.ljust(32, b"\x00")

        # Request automatically handles acknowledgement
        await self.connection.request(
            packets.Device.SetLabel(label=label_bytes),
        )

        self._label = label

        if self._state is not None:
            self._state.label = label
            await self._schedule_refresh()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "set_label",
                "action": "change",
                "values": {"label": label},
            }
        )

    async def get_power(self) -> int:
        """Get device power state.

        Always fetches from device.

        Returns:
            Power level as integer (0 for off, 65535 for on)

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            level = await device.get_power()
            print(f"Power: {'ON' if level > 0 else 'OFF'}")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetPower())

        # Power level is uint16 (0 or 65535)
        power_level = state.level
        # Update state if it exists
        if self._state is not None:
            self._state.power = power_level
            self._state.last_updated = time.time()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_power",
                "action": "query",
                "reply": {"level": power_level},
            }
        )
        return power_level

    async def set_power(self, level: bool | int) -> None:
        """Set device power state.

        Args:
            level: True/65535 to turn on, False/0 to turn off

        Raises:
            ValueError: If integer value is not 0 or 65535
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            # Turn on device with boolean
            await device.set_power(True)

            # Turn on device with integer
            await device.set_power(65535)

            # Turn off device
            await device.set_power(False)
            await device.set_power(0)
            ```
        """
        # Power level: 0 for off, 65535 for on
        if isinstance(level, bool):
            power_level = 65535 if level else 0
        elif isinstance(level, int):
            if level not in (0, 65535):
                raise ValueError(f"Power level must be 0 or 65535, got {level}")
            power_level = level

        # Request automatically handles acknowledgement
        await self.connection.request(
            packets.Device.SetPower(level=power_level),
        )

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "set_power",
                "action": "change",
                "values": {"level": power_level},
            }
        )

        if self._state is not None:
            await self._schedule_refresh()

    async def ping(self) -> float:
        """Measure the round-trip time to the device without changing its state.

        Sends an echo request whose 64-byte payload is an 8-byte counter
        followed by random bytes, and waits for the echo response carrying
        the same payload. Responses with a different payload are ignored.
        The connection's normal retransmission applies.

        Returns:
            Round-trip time in seconds

        Raises:
            LifxTimeoutError: If no matching response arrives before the deadline
            LifxConnectionError: If the connection fails

        Example:
            ```python
            rtt = await device.ping()
            print(f"{rtt * 1000:.1f} ms")
            ```
        """
        payload = next(self._ping_counter).to_bytes(8, "big") + secrets.token_bytes(56)
        started = time.perf_counter()
        await self.connection.echo(payload)
        return time.perf_counter() - started

    async def get_version(self) -> DeviceVersion:
        """Get device version information.

        Always fetches from device.

        Returns:
            DeviceVersion with vendor and product fields

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            version = await device.get_version()
            print(f"Vendor: {version.vendor}, Product: {version.product}")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetVersion())

        version = DeviceVersion(
            vendor=state.vendor,
            product=state.product,
        )

        self._version = version

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_version",
                "action": "query",
                "reply": {"vendor": state.vendor, "product": state.product},
            }
        )
        return version

    async def get_info(self) -> DeviceInfo:
        """Get device runtime information.

        Always fetches from device.

        Returns:
            DeviceInfo with time, uptime, and downtime

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            info = await device.get_info()
            uptime_hours = info.uptime / 1e9 / 3600
            print(f"Uptime: {uptime_hours:.1f} hours")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetInfo())

        info = DeviceInfo(time=state.time, uptime=state.uptime, downtime=state.downtime)

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_info",
                "action": "query",
                "reply": {
                    "time": state.time,
                    "uptime": state.uptime,
                    "downtime": state.downtime,
                },
            }
        )
        return info

    async def get_wifi_info(self) -> WifiInfo:
        """Get device WiFi module information.

        Always fetches from device.
        If host firmware has not already been fetched, this also requests and
        caches it because the firmware version determines whether RSSI is
        reported in dB or dBm.

        Returns:
            WifiInfo with signal strength and RSSI

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            wifi_info = await device.get_wifi_info()
            print(f"WiFi signal: {wifi_info.signal}")
            print(f"WiFi RSSI: {wifi_info.rssi}")
            ```
        """
        self._refuse_on_connectivity(Connectivity.THREAD, "get_wifi_info")

        # Fetch firmware alongside WiFi info when it has not already been cached.
        # Firmware determines whether the RSSI unit is dB or dBm.
        wifi_request = self.connection.request(packets.Device.GetWifiInfo())
        if self._host_firmware is None:
            state, host_firmware = await asyncio.gather(
                wifi_request, self.get_host_firmware()
            )
        else:
            state = await wifi_request
            host_firmware = self._host_firmware
        state = self._raise_if_unhandled(state)

        # Extract WiFi info from response
        wifi_info = WifiInfo(signal=state.signal, host_firmware=host_firmware)

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_wifi_info",
                "action": "query",
                "reply": {
                    "signal": state.signal,
                    "rssi": wifi_info.rssi,
                    "rssi_unit": wifi_info.rssi_unit,
                },
            }
        )
        return wifi_info

    async def get_host_firmware(self) -> FirmwareInfo:
        """Get device host (WiFi module) firmware information.

        Always fetches from device.

        Returns:
            FirmwareInfo with build timestamp and version

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            firmware = await device.get_host_firmware()
            print(f"Firmware: v{firmware.version_major}.{firmware.version_minor}")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetHostFirmware())

        firmware = FirmwareInfo(
            build=state.build,
            version_major=state.version_major,
            version_minor=state.version_minor,
        )

        self._host_firmware = firmware

        # UDP has no session for a reboot to drop, so this object can be the
        # first to see a firmware update: re-resolve capabilities resolved for
        # an earlier version. Capabilities a caller set directly are left alone.
        if (
            self._capabilities is not None
            and self._capabilities_firmware is not None
            and not self.is_unknown_product
            and self._capabilities_firmware
            != (firmware.version_major, firmware.version_minor)
        ):
            self._resolve_capabilities(self._capabilities.pid, firmware)

        # Recalculate the MAC now that we have firmware info. Unconditional:
        # get_mac_address() re-derives only when the firmware it cached against
        # has changed, and an update across the 3.70 boundary changes the answer.
        await self.get_mac_address()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_host_firmware",
                "action": "query",
                "reply": {
                    "build": state.build,
                    "version_major": state.version_major,
                    "version_minor": state.version_minor,
                },
            }
        )
        return firmware

    async def get_wifi_firmware(self) -> FirmwareInfo:
        """Get device WiFi module firmware information.

        Always fetches from device.

        Returns:
            FirmwareInfo with build timestamp and version

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            wifi_fw = await device.get_wifi_firmware()
            print(f"WiFi Firmware: v{wifi_fw.version_major}.{wifi_fw.version_minor}")
            ```
        """
        self._refuse_on_connectivity(Connectivity.THREAD, "get_wifi_firmware")
        return await self._request_wifi_firmware()

    async def _request_wifi_firmware(self) -> FirmwareInfo:
        """Request and cache the WiFi firmware without the connectivity guard.

        The shared state batch predates the Thread guard on
        :meth:`get_wifi_firmware` and sends this query to every device, so it
        calls here directly: a refresh on an observed Thread device must not
        start failing because the public method now refuses it.

        Returns:
            FirmwareInfo with build timestamp and version
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetWifiFirmware())

        firmware = FirmwareInfo(
            build=state.build,
            version_major=state.version_major,
            version_minor=state.version_minor,
        )

        self._wifi_firmware = firmware

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_wifi_firmware",
                "action": "query",
                "reply": {
                    "build": state.build,
                    "version_major": state.version_major,
                    "version_minor": state.version_minor,
                },
            }
        )
        return firmware

    async def get_thread_info(self) -> ThreadInfo:
        """Get device Thread radio information.

        Always fetches from the device: link health is volatile, so nothing
        here is cached. The query is refused once the device is evidenced as
        WiFi, because WiFi and Thread are mutually exclusive firmware
        installs and WiFi firmware cannot answer ``ThreadGetInfo``. A device
        that has not yet answered anything and carries no discovery metadata is
        queried and answers for itself.

        Returns:
            ThreadInfo with routing role, network name and link health

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If the device is on WiFi firmware or
                does not support this command

        Example:
            ```python
            thread_info = await device.get_thread_info()
            print(f"Thread role: {thread_info.role.name}")
            print(f"Thread RSSI: {thread_info.rssi} {thread_info.rssi_unit}")
            ```
        """
        self._refuse_on_connectivity(Connectivity.WIFI, "get_thread_info")

        state = self._raise_if_unhandled(
            await self.connection.request(packets.Thread.GetInfo())
        )

        link_health = state.link_health
        thread_info = ThreadInfo(
            rloc=state.rloc16,
            network_name=state.network_name.rstrip(b"\x00").decode(
                "utf-8", errors="replace"
            ),
            role=state.role,
            next_hop=link_health.rloc16,
            link_quality_in=link_health.link_quality_in,
            link_quality_out=link_health.link_quality_out,
            link_margin_db=link_health.link_margin_db,
        )

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_thread_info",
                "action": "query",
                "reply": thread_info.as_dict,
            }
        )
        return thread_info

    def _evidenced_connectivity(self) -> Connectivity | None:
        """Return the connectivity the device has actually given evidence for.

        An observed frame-address report is evidence in both directions, and
        so is an mDNS TXT record, whichever radio it names. The WiFi default a
        device carries before either exists is not evidence of anything.
        """
        observed = self.connection.thread_connection
        if observed is not None:
            return Connectivity.THREAD if observed else Connectivity.WIFI
        return self._connectivity_metadata

    def _refuse_on_connectivity(self, refused: Connectivity, method: str) -> None:
        """Refuse a radio-specific query the device's firmware cannot answer.

        WiFi and Thread are mutually exclusive firmware installs, so there is
        no opt-in: the packet has no meaning on the other radio.

        Args:
            refused: The connectivity on which ``method`` cannot work
            method: Name of the calling method, for the error message

        Raises:
            LifxUnsupportedCommandError: If the device is evidenced as
                ``refused``
        """
        if self._evidenced_connectivity() is refused:
            radio = "Thread" if refused is Connectivity.THREAD else "WiFi"
            raise LifxUnsupportedCommandError(
                f"{method}() is not supported on a {radio} device: "
                f"{radio} firmware cannot answer this query"
            )

    def _refuse_thread_frames(self, caller: str, *, enable_thread: bool) -> None:
        """Refuse to stream animation frames to a device evidenced as Thread.

        A Thread mesh is not built for the steady stream of frames a software
        effect or a direct frame sender produces. Unlike the radio-specific
        queries, frames do reach a Thread device, so the caller can opt in.
        The same evidence rule applies: an observed frame-address report or
        an mDNS record, never the WiFi default of a device not yet heard from.

        Args:
            caller: The entry point that would stream, for the error message
            enable_thread: The caller's opt-in; True streams without a word

        Raises:
            LifxUnsupportedCommandError: If the device is evidenced as Thread
                and ``enable_thread`` is False
        """
        if enable_thread or self._evidenced_connectivity() is not Connectivity.THREAD:
            return
        raise LifxUnsupportedCommandError(
            f"{caller} would stream animation frames to {self.serial}, a Thread "
            "device, and a Thread mesh is not built for that traffic. Pass "
            "enable_thread=True to stream to it anyway"
        )

    async def get_location(self) -> CollectionInfo:
        """Get device location information.

        Always fetches from device.

        Returns:
            CollectionInfo with location UUID, label, and updated timestamp

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            location = await device.get_location()
            print(f"Location: {location.label}")
            print(f"Location ID: {location.uuid}")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetLocation())

        location = CollectionInfo(
            uuid=state.location.hex(),
            label=state.label,
            updated_at=state.updated_at,
        )

        self._location = location
        if self._state is not None:
            self._state.location = location

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_location",
                "action": "query",
                "reply": {
                    "location": state.location.hex(),
                    "label": state.label,
                    "updated_at": state.updated_at,
                },
            }
        )
        return location

    async def set_location(
        self, label: str, *, discover_timeout: float = DISCOVERY_TIMEOUT
    ) -> None:
        """Set device location information.

        Automatically discovers devices on the network to check if any device already
        has the target location label. If found, reuses that existing UUID to ensure
        devices with the same label share the same location UUID. If not found,
        generates a new UUID for this label.

        Args:
            label: Location label (max 32 characters)
            discover_timeout: Timeout for device discovery in seconds

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            ValueError: If label is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            # Set device location
            await device.set_location("Living Room")

            # If another device already has "Kitchen" location, this device will
            # join that existing location UUID
            await device.set_location("Kitchen")
            ```
        """
        # Validate label
        if not label:
            raise ValueError("Label cannot be empty")
        if len(label) > 32:
            raise ValueError(f"Label must be max 32 characters, got {len(label)}")

        # Import here to avoid circular dependency
        from lifx.network.discovery import discover_devices

        # Discover all devices to check for existing label
        location_uuid_to_use: bytes | None = None

        try:
            # Check each device for the target label
            discoveries = discover_devices(
                timeout=discover_timeout,
                device_timeout=self._timeout,
                max_retries=self._max_retries,
            )
            async with aclosing(discoveries):
                async for disc in discoveries:
                    temp_conn = DeviceConnection(
                        serial=disc.serial,
                        ip=disc.ip,
                        port=disc.port,
                        timeout=self._timeout,
                        max_retries=self._max_retries,
                    )

                    try:
                        # Get location info using new request() API
                        state_packet = await temp_conn.request(
                            packets.Device.GetLocation()
                        )

                        # Check if this device has the target label
                        if (
                            state_packet.label == label
                            and state_packet.location is not None
                            and isinstance(state_packet.location, bytes)
                        ):
                            location_uuid_to_use = state_packet.location
                            assert location_uuid_to_use is not None
                            _LOGGER.debug(
                                {
                                    "action": "device.set_location",
                                    "location_found": True,
                                    "label": label,
                                    "uuid": location_uuid_to_use.hex(),
                                }
                            )
                            break

                    except Exception as e:
                        _LOGGER.debug(
                            {
                                "action": "device.set_location",
                                "discovery_query_failed": True,
                                "reason": str(e),
                            }
                        )
                        continue

                    finally:
                        await temp_conn.close()

        except Exception as e:
            _LOGGER.warning(
                {
                    "warning": "Discovery failed, will generate new UUID",
                    "reason": str(e),
                }
            )

        # If no existing location with target label found, generate new UUID
        if location_uuid_to_use is None:
            location_uuid = uuid.uuid5(LIFX_LOCATION_NAMESPACE, label)
            location_uuid_to_use = location_uuid.bytes

        # Encode label for protocol
        label_bytes = label.encode("utf-8")[:32].ljust(32, b"\x00")

        # Always use current time as updated_at timestamp
        updated_at = int(time.time() * 1e9)

        # Update this device
        await self.connection.request(
            packets.Device.SetLocation(
                location=location_uuid_to_use, label=label_bytes, updated_at=updated_at
            ),
        )

        self._location = CollectionInfo(
            uuid=location_uuid_to_use.hex(), label=label, updated_at=updated_at
        )

        if self._state is not None:
            self._state.location.uuid = location_uuid_to_use.hex()
            self._state.location.label = label
            self._state.location.updated_at = updated_at
            await self._schedule_refresh()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "set_location",
                "action": "change",
                "values": {
                    "location": location_uuid_to_use.hex(),
                    "label": label,
                    "updated_at": updated_at,
                },
            }
        )

    async def get_group(self) -> CollectionInfo:
        """Get device group information.

        Always fetches from device.

        Returns:
            CollectionInfo with group UUID, label, and updated timestamp

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxProtocolError: If response is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            group = await device.get_group()
            print(f"Group: {group.label}")
            print(f"Group ID: {group.uuid}")
            ```
        """
        # Request automatically unpacks response
        state = await self.connection.request(packets.Device.GetGroup())

        group = CollectionInfo(
            uuid=state.group.hex(),
            label=state.label,
            updated_at=state.updated_at,
        )

        self._group = group
        if self._state is not None:
            self._state.group = group

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "get_group",
                "action": "query",
                "reply": {
                    "uuid": state.group.hex(),
                    "label": state.label,
                    "updated_at": state.updated_at,
                },
            }
        )
        return group

    async def set_group(
        self, label: str, *, discover_timeout: float = DISCOVERY_TIMEOUT
    ) -> None:
        """Set device group information.

        Automatically discovers devices on the network to check if any device already
        has the target group label. If found, reuses that existing UUID to ensure
        devices with the same label share the same group UUID. If not found,
        generates a new UUID for this label.

        Args:
            label: Group label (max 32 characters)
            discover_timeout: Timeout for device discovery in seconds

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            ValueError: If label is invalid
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            # Set device group
            await device.set_group("Bedroom Lights")

            # If another device already has "Upstairs" group, this device will
            # join that existing group UUID
            await device.set_group("Upstairs")
            ```
        """
        # Validate label
        if not label:
            raise ValueError("Label cannot be empty")
        if len(label) > 32:
            raise ValueError(f"Label must be max 32 characters, got {len(label)}")

        # Import here to avoid circular dependency
        from lifx.network.discovery import discover_devices

        # Discover all devices to check for existing label
        group_uuid_to_use: bytes | None = None

        try:
            # Check each device for the target label
            discoveries = discover_devices(
                timeout=discover_timeout,
                device_timeout=self._timeout,
                max_retries=self._max_retries,
            )
            async with aclosing(discoveries):
                async for disc in discoveries:
                    temp_conn = DeviceConnection(
                        serial=disc.serial,
                        ip=disc.ip,
                        port=disc.port,
                        timeout=self._timeout,
                        max_retries=self._max_retries,
                    )

                    try:
                        # Get group info using new request() API
                        state_packet = await temp_conn.request(
                            packets.Device.GetGroup()
                        )

                        # Check if this device has the target label
                        if (
                            state_packet.label == label
                            and state_packet.group is not None
                            and isinstance(state_packet.group, bytes)
                        ):
                            group_uuid_to_use = state_packet.group
                            assert group_uuid_to_use is not None
                            _LOGGER.debug(
                                {
                                    "action": "device.set_group",
                                    "group_found": True,
                                    "label": label,
                                    "uuid": group_uuid_to_use.hex(),
                                }
                            )
                            break

                    except Exception as e:
                        _LOGGER.debug(
                            {
                                "action": "device.set_group",
                                "discovery_query_failed": True,
                                "reason": str(e),
                            }
                        )
                        continue

                    finally:
                        await temp_conn.close()

        except Exception as e:
            _LOGGER.warning(
                {
                    "warning": "Discovery failed, will generate new UUID",
                    "reason": str(e),
                }
            )

        # If no existing group with target label found, generate new UUID
        if group_uuid_to_use is None:
            group_uuid = uuid.uuid5(LIFX_GROUP_NAMESPACE, label)
            group_uuid_to_use = group_uuid.bytes

        # Encode label for protocol
        label_bytes = label.encode("utf-8")[:32].ljust(32, b"\x00")

        # Always use current time as updated_at timestamp
        updated_at = int(time.time() * 1e9)

        # Update this device
        await self.connection.request(
            packets.Device.SetGroup(
                group=group_uuid_to_use, label=label_bytes, updated_at=updated_at
            ),
        )

        self._group = CollectionInfo(
            uuid=group_uuid_to_use.hex(), label=label, updated_at=updated_at
        )

        if self._state is not None:
            self._state.group.uuid = group_uuid_to_use.hex()
            self._state.group.label = label
            self._state.group.updated_at = updated_at
            await self._schedule_refresh()

        _LOGGER.debug(
            {
                "class": "Device",
                "method": "set_group",
                "action": "change",
                "values": {
                    "group": group_uuid_to_use.hex(),
                    "label": label,
                    "updated_at": updated_at,
                },
            }
        )

    async def set_reboot(self) -> None:
        """Reboot the device.

        This sends a reboot command to the device. The device will disconnect
        and restart. You should disconnect from the device after calling this method.

        Raises:
            LifxDeviceNotFoundError: If device is not connected
            LifxTimeoutError: If device does not respond
            LifxUnsupportedCommandError: If device doesn't support this command

        Example:
            ```python
            async with device:
                await device.set_reboot()
                # Device will reboot, connection will be lost
            ```

        Note:
            After rebooting, you may need to wait 10-30 seconds before the device
            comes back online and is discoverable again.
        """
        # Send reboot request
        await self.connection.request(
            packets.Device.SetReboot(),
        )
        _LOGGER.debug(
            {
                "class": "Device",
                "method": "set_reboot",
                "action": "change",
                "values": {},
            }
        )

    async def close(self) -> None:
        """Close device connection and cleanup resources.

        Cancels any pending refresh tasks and closes the network connection.
        Called automatically when exiting the async context manager.
        """
        self._is_closed = True
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass
        await self.connection.close()

    @property
    def state(self) -> StateT | None:
        """Get device state if available.

        State is populated by the connect() factory method or by calling
        _initialize_state() directly. Returns None if state has not been initialized.

        Returns:
            State with current device state, or None if not initialized
        """
        return self._state

    def _create_capabilities(self) -> DeviceCapabilities:
        """Create DeviceCapabilities instance from product registry.

        Returns:
            DeviceCapabilities instance

        Raises:
            RuntimeError: If capabilities have not been loaded
        """
        assert self._capabilities is not None
        product_info = self._capabilities

        return DeviceCapabilities(
            has_color=product_info.has_color,
            has_multizone=product_info.has_multizone,
            has_chain=product_info.has_chain,
            has_matrix=product_info.has_matrix,
            has_infrared=product_info.has_infrared,
            has_hev=product_info.has_hev,
            has_extended_multizone=product_info.has_extended_multizone,
            kelvin_min=(
                product_info.temperature_range.min
                if product_info.temperature_range
                else None
            ),
            kelvin_max=(
                product_info.temperature_range.max
                if product_info.temperature_range
                else None
            ),
        )

    @property
    def fetch_wifi_info(self) -> bool:
        """Whether state fetches include the WiFi signal strength.

        Toggle this to start or stop collecting ``state.wifi_info`` readings.
        It takes effect from the next state initialization or refresh, which
        stores None for signal and rssi while disabled rather than leaving an
        unbounded-age reading behind a freshly stamped ``last_updated``.

        Example:
            ```python
            device.fetch_wifi_info = True
            await device.refresh_state()
            print(device.state.wifi_info.rssi)
            ```
        """
        return self._fetch_wifi_info

    @fetch_wifi_info.setter
    def fetch_wifi_info(self, enabled: bool) -> None:
        """Enable or disable the WiFi signal query."""
        self._fetch_wifi_info = enabled

    @property
    def fetch_thread_info(self) -> bool:
        """Whether state fetches include Thread mesh information.

        Toggle this to start or stop collecting ``state.thread_info``. It takes
        effect from the next state initialization or refresh, which stores None
        while disabled rather than leaving a stale reading behind a freshly
        stamped ``last_updated``. On a device evidenced as WiFi the query is
        refused before any packet is sent and the field stays None.

        Example:
            ```python
            if device.connectivity is Connectivity.THREAD:
                device.fetch_thread_info = True
            await device.refresh_state()
            print(device.state.thread_info)
            ```
        """
        return self._fetch_thread_info

    @fetch_thread_info.setter
    def fetch_thread_info(self, enabled: bool) -> None:
        """Enable or disable the Thread information query."""
        self._fetch_thread_info = enabled

    @property
    def fetch_radio_info(self) -> bool:
        """Whether state fetches include the reading for the device's own radio.

        With this set, each state initialization or refresh sends the WiFi
        signal query on a device evidenced as WiFi and the Thread information
        query on a device evidenced as Thread. While connectivity is unknown,
        before any response and without an mDNS record, neither is
        sent, so the first reading arrives with the first refresh after the
        device has answered. :attr:`fetch_wifi_info` and
        :attr:`fetch_thread_info` remain independent explicit switches.
        """
        return self._fetch_radio_info

    @fetch_radio_info.setter
    def fetch_radio_info(self, enabled: bool) -> None:
        """Enable or disable the connectivity-matched radio query."""
        self._fetch_radio_info = enabled

    @property
    def fetch_ambient_light(self) -> bool:
        """Whether state fetches include the ambient light sensor.

        Toggle this to start or stop collecting ``state.ambient_light``
        readings. It takes effect from the next state initialization or
        refresh, which stores None while disabled rather than leaving an
        unbounded-age reading behind a freshly stamped ``last_updated``. Only
        lights expose the sensor, so this is ignored by the base ``Device``
        class.
        """
        return self._fetch_ambient_light

    @fetch_ambient_light.setter
    def fetch_ambient_light(self, enabled: bool) -> None:
        """Enable or disable the ambient light query."""
        self._fetch_ambient_light = enabled

    @staticmethod
    def _schedule_request(
        coro: Coroutine[Any, Any, _T], pending: list[asyncio.Future[Any]]
    ) -> asyncio.Task[_T]:
        """Start a request immediately and record it for failure cleanup.

        State initialization runs its requests as tasks rather than through
        ``asyncio.gather``: a task keeps its own result type no matter how many
        requests the batch grows to, while gather is only typed per-argument up
        to six.

        Args:
            coro: Request coroutine to schedule
            pending: List collecting every scheduled task for cleanup

        Returns:
            The scheduled task
        """
        task = asyncio.ensure_future(coro)
        pending.append(task)
        return task

    @staticmethod
    async def _discard_pending(pending: list[asyncio.Future[Any]]) -> None:
        """Cancel requests still in flight and consume their outcomes.

        Without this, a failure part-way through awaiting the batch leaves the
        remaining tasks unretrieved, which asyncio reports as "exception was
        never retrieved" long after the original error surfaced.

        Args:
            pending: Tasks scheduled by :meth:`_schedule_request`
        """
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    async def _await_batch(pending: list[asyncio.Future[Any]]) -> None:
        """Wait for every scheduled request, surfacing the first failure.

        Awaiting the tasks one at a time in a fixed order hides a fast failure
        behind the full retry deadline of every request ahead of it, so a device
        that answers StateUnhandled in milliseconds still takes the best part of
        a minute to fail. Waiting on the batch as a whole restores the fail-fast
        behaviour ``asyncio.gather`` had.

        Args:
            pending: Tasks scheduled by :meth:`_schedule_request`

        Raises:
            BaseException: Whatever the first failing request raised
        """
        done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            if task.cancelled() or task.exception() is not None:
                await task

    async def _fetch_optional(
        self, name: str, coro: Coroutine[Any, Any, OptionalT]
    ) -> OptionalT | None:
        """Run an opt-in telemetry query, returning None if the device refuses.

        Opt-in readings are additive: a device that does not answer one must
        still initialize and refresh its state, leaving that field None rather
        than failing the whole batch.

        Args:
            name: Query name, for the warning logged when it fails
            coro: Query coroutine to run

        Returns:
            The reading, or None when the device did not supply one
        """
        try:
            return await coro
        except LifxError as e:
            _LOGGER.warning(
                {
                    "class": "Device",
                    "method": "_fetch_optional",
                    "action": "optional_query_failed",
                    "query": name,
                    "serial": self.serial,
                    "error": str(e),
                }
            )
            return None

    async def _fetch_wifi_signal(self) -> float | None:
        """Query the WiFi signal strength when enabled, else return None.

        Returns the raw signal rather than a :class:`WifiInfo` so the query can
        join the state batch: the host firmware that classifies the RSSI unit
        is fetched by that same batch.

        Returns:
            WiFi signal strength, or None when WiFi info is not fetched or the
            device did not answer the query
        """
        if not self._wants_wifi_info():
            return None

        return await self._fetch_optional("wifi_info", self._request_wifi_signal())

    async def _fetch_thread_reading(self) -> ThreadInfo | None:
        """Query Thread mesh information when enabled, else return None.

        Returns:
            ThreadInfo, or None when Thread info is not fetched or the device
            did not answer the query
        """
        if not self._wants_thread_info():
            return None

        return await self._fetch_optional("thread_info", self.get_thread_info())

    def _wants_wifi_info(self) -> bool:
        """Whether this fetch should send the WiFi signal query."""
        return self._fetch_wifi_info or (
            self._fetch_radio_info
            and self._evidenced_connectivity() is Connectivity.WIFI
        )

    def _wants_thread_info(self) -> bool:
        """Whether this fetch should send the Thread information query."""
        return self._fetch_thread_info or (
            self._fetch_radio_info
            and self._evidenced_connectivity() is Connectivity.THREAD
        )

    async def _request_wifi_signal(self) -> float | None:
        """Request the WiFi signal strength from the device.

        Returns:
            WiFi signal strength
        """
        state = await self.connection.request(packets.Device.GetWifiInfo())
        return state.signal

    async def _probe_host_firmware(self) -> FirmwareInfo | None:
        """Ask a device of unknown firmware for its host firmware, alone.

        Sent before the setup burst, so a device that cannot take overlapping
        requests is known before the burst reaches it, and a device that can
        is released to run the burst in parallel. Skipped once the device's
        verdict is known, from a reply or a caller's hint. See
        :attr:`serialized`.

        Returns:
            The host firmware when it was fetched, else None
        """
        if self.serialized is not None:
            return None
        return await self.get_host_firmware()

    def _schedule_common_requests(
        self,
        pending: list[asyncio.Future[Any]],
        *,
        host_firmware: FirmwareInfo | None = None,
    ) -> _CommonStateRequests:
        """Start the state requests every device shares.

        Every request starts here and runs in parallel. The WiFi signal is one
        of them: it joins the batch when enabled and resolves to None when it is
        not. get_version() joins only when capabilities are not already loaded,
        saving that round-trip when they are.

        Subclasses add their own requests to the same ``pending`` list so those
        run alongside these rather than costing another round-trip.

        Args:
            pending: List collecting every scheduled task for cleanup
            host_firmware: Host firmware :meth:`_probe_host_firmware` just
                fetched, used instead of asking again

        Returns:
            The scheduled tasks, to be resolved by :meth:`_resolve_common_requests`
        """
        return _CommonStateRequests(
            host_firmware=self._schedule_request(
                self.get_host_firmware()
                if host_firmware is None
                else _already(host_firmware),
                pending,
            ),
            wifi_firmware=self._schedule_request(
                self._request_wifi_firmware(), pending
            ),
            location=self._schedule_request(self.get_location(), pending),
            group=self._schedule_request(self.get_group(), pending),
            wifi_signal=self._schedule_request(self._fetch_wifi_signal(), pending),
            thread_info=self._schedule_request(self._fetch_thread_reading(), pending),
            version=(
                None
                if self._capabilities is not None
                else self._schedule_request(self.get_version(), pending)
            ),
        )

    async def _resolve_common_requests(
        self,
        requests: _CommonStateRequests,
        pending: list[asyncio.Future[Any]],
    ) -> _CommonState:
        """Wait for the whole batch and assemble the shared state fields.

        This owns the parts every device gets wrong the same way - fail-fast
        awaiting, cancelling the requests still in flight, deriving capabilities
        from the version response - so a subclass only spells out the requests
        and the state type that are actually its own. The batch as a whole is
        awaited, so a caller's own tasks in ``pending`` have finished too and
        their results can be read without awaiting again.

        Args:
            requests: Tasks from :meth:`_schedule_common_requests`
            pending: Every task scheduled for this state fetch

        Returns:
            The finished shared state fields

        Raises:
            LifxTimeoutError: If device does not respond within timeout
            LifxDeviceNotFoundError: If device cannot be reached
            LifxProtocolError: If responses are invalid
        """
        try:
            await self._await_batch(pending)
            host_firmware = requests.host_firmware.result()
            if requests.version is not None:
                await self._load_capabilities(requests.version.result(), host_firmware)
        except BaseException:
            await self._discard_pending(pending)
            raise

        capabilities = self._create_capabilities()

        # Get MAC address (already calculated in get_host_firmware)
        mac_address = await self.get_mac_address()

        # Get model name
        assert self._capabilities is not None

        return _CommonState(
            model=self._capabilities.name,
            mac_address=mac_address,
            capabilities=capabilities,
            host_firmware=host_firmware,
            wifi_firmware=requests.wifi_firmware.result(),
            wifi_info=WifiInfo(
                signal=requests.wifi_signal.result(), host_firmware=host_firmware
            ),
            thread_info=requests.thread_info.result(),
            location=requests.location.result(),
            group=requests.group.result(),
        )

    async def _initialize_state(self) -> StateT:
        """Initialize device state transactionally.

        Fetches all required device state in parallel and creates the state instance.
        This is an all-or-nothing operation - either all state is fetched successfully
        or an exception is raised.

        Raises:
            LifxTimeoutError: If device does not respond within timeout
            LifxDeviceNotFoundError: If device cannot be reached
            LifxProtocolError: If responses are invalid
        """
        probed = await self._probe_host_firmware()
        pending: list[asyncio.Future[Any]] = []
        requests = self._schedule_common_requests(pending, host_firmware=probed)
        label_task = self._schedule_request(self.get_label(), pending)
        power_task = self._schedule_request(self.get_power(), pending)

        common = await self._resolve_common_requests(requests, pending)

        # Create state instance
        # Cast is needed because when Device is used directly, StateT = DeviceState
        # Subclasses override this method to create their specific state type
        self._state = cast(
            StateT,
            DeviceState(
                model=common.model,
                label=label_task.result(),
                serial=self.serial,
                mac_address=common.mac_address,
                capabilities=common.capabilities,
                power=power_task.result(),
                host_firmware=common.host_firmware,
                wifi_firmware=common.wifi_firmware,
                wifi_info=common.wifi_info,
                thread_info=common.thread_info,
                location=common.location,
                group=common.group,
                last_updated=time.time(),
            ),
        )

        return self._state

    async def refresh_state(self) -> None:
        """Refresh device state from hardware.

        On a device whose state has not been initialized yet, this delegates to
        :meth:`_initialize_state`, which populates the whole state: the
        semi-static fields (host and WiFi firmware versions, location, group)
        alongside label and power, and the WiFi signal when
        :attr:`fetch_wifi_info` is set.

        On an already-initialized device this re-queries what can change without
        the library knowing - label and power, plus the opt-in WiFi reading -
        and stamps ``last_updated`` from those readings. The semi-static fields
        are deliberately left alone: they are cached because a firmware version
        or group assignment does not change under a running application.

        Subclasses extend this with the volatile state their devices expose:
        :class:`~lifx.devices.light.Light` replaces the label and power queries
        with a single colour request that returns all three, and its own
        subclasses add zones, tiles, infrared, HEV and ceiling components.

        Raises:
            LifxTimeoutError: If device does not respond
            LifxDeviceNotFoundError: If device cannot be reached
        """
        if not self._state:
            await self._initialize_state()
            return

        pending: list[asyncio.Future[Any]] = []
        label_task = self._schedule_request(self.get_label(), pending)
        power_task = self._schedule_request(self.get_power(), pending)
        wifi_signal_task = self._schedule_request(self._fetch_wifi_signal(), pending)
        thread_info_task = self._schedule_request(self._fetch_thread_reading(), pending)

        try:
            await self._await_batch(pending)
        except BaseException:
            await self._discard_pending(pending)
            raise

        self._state.label = label_task.result()
        self._state.power = power_task.result()
        # Assigned unconditionally: with the query disabled the signal is None,
        # so the field reports "not fetched" instead of an unbounded-age reading
        # carried behind a freshly stamped last_updated.
        self._state.wifi_info = WifiInfo(
            signal=wifi_signal_task.result(),
            host_firmware=self._state.host_firmware,
        )
        self._state.thread_info = thread_info_task.result()

        self._state.last_updated = time.time()

    async def _schedule_refresh(self) -> None:
        """Schedule debounced state refresh.

        Schedules a refresh task that waits for STATE_REFRESH_DEBOUNCE_MS milliseconds
        before executing. If another refresh is scheduled before the delay expires,
        the previous task is cancelled and a new one is scheduled.

        This ensures that rapid state changes only trigger one refresh.
        """
        from lifx.const import STATE_REFRESH_DEBOUNCE_MS

        if self._is_closed:
            return

        # Cancel existing refresh task if running
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass

        # Schedule new refresh task
        async def _debounced_refresh() -> None:
            try:
                await asyncio.sleep(STATE_REFRESH_DEBOUNCE_MS / 1000.0)
                if not self._is_closed:
                    async with self._refresh_lock:
                        await self.refresh_state()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                _LOGGER.warning(
                    {
                        "class": "Device",
                        "method": "_schedule_refresh",
                        "action": "refresh_failed",
                        "error": str(e),
                    }
                )

        self._refresh_task = asyncio.create_task(_debounced_refresh())

    @property
    def label(self) -> str | None:
        """Get cached label if available.

        Use get_label() to fetch from device.

        Returns:
            Device label or None if never fetched.
        """
        if self._state is not None:
            return self._state.label
        elif self._label is not None:
            return self._label
        return None

    @property
    def serialized(self) -> bool | None:
        """Whether this device takes one request at a time.

        A device whose host firmware major version is 1 (the Color 1000 and
        Color 1000 BR30, for example) reboots when a request reaches it while
        it is still answering the previous one. The library therefore sends
        it one request at a time, with a short pause after each, through one
        queue shared by every connection to the device in this process.

        ``True`` for host firmware major version 1, ``False`` for any other,
        and ``None`` while the firmware is not known yet. A device of unknown
        firmware is also sent one request at a time, and its setup asks for
        the host firmware alone first, so a newer device pays about one extra
        round trip on first contact.

        The value comes from any ``StateHostFirmware`` reply the device has
        sent on any connection, or from a hint set here or passed as
        ``serialized=`` to the constructor, ``from_ip()`` or ``connect()``. A
        caller that stores the verdict per device (it cannot change: 1.x
        firmware cannot be upgraded to 2.x) passes it back to skip the probe.
        A reply always outranks a hint, and a WARNING is logged when the two
        disagree. Setting ``None`` clears the hint.
        """
        return device_gate.serialized(self.serial)

    @serialized.setter
    def serialized(self, value: bool | None) -> None:
        device_gate.set_hint(self.serial, value)

    @property
    def connectivity(self) -> Connectivity:
        """How this device's radio reaches the network.

        The device's own frame address report is authoritative: once any
        correlated response has been observed, its ``thread_connection`` bit
        determines the value in both directions. Until then the value comes
        from discovery metadata (the mDNS TXT record), defaulting to
        :attr:`Connectivity.WIFI`.

        This makes the value correct for devices found over UDP broadcast,
        :meth:`from_ip`, or a won ``find_by_serial()`` race, none of which
        carry an mDNS TXT record.

        The value does not authenticate the device or change its routing,
        retry, or tuning behaviour. It does gate the radio-specific queries:
        :meth:`get_wifi_info` and :meth:`get_wifi_firmware` are refused once
        the device is evidenced as Thread, and :meth:`get_thread_info` once it
        is evidenced as WiFi, because each firmware install can only answer
        its own radio's packets.
        """
        observed = self.connection.thread_connection
        if observed is not None:
            return Connectivity.THREAD if observed else Connectivity.WIFI
        return self._connectivity

    @property
    def version(self) -> DeviceVersion | None:
        """Get cached version if available.

        Use get_version() to fetch from device.

        Returns:
            Device version or None if never fetched.
        """
        return self._version

    @property
    def host_firmware(self) -> FirmwareInfo | None:
        """Get cached host firmware if available.

        Use get_host_firmware() to fetch from device.

        Returns:
            Firmware info or None if never fetched.
        """
        if self._state is not None:
            return self._state.host_firmware
        elif self._host_firmware is not None:
            return self._host_firmware
        return None

    @property
    def wifi_firmware(self) -> FirmwareInfo | None:
        """Get cached wifi firmware if available.

        Use get_wifi_firmware() to fetch from device.

        Returns:
            Firmware info or None if never fetched.
        """
        if self._state is not None:
            return self._state.wifi_firmware
        elif self._wifi_firmware is not None:
            return self._wifi_firmware
        return None

    @property
    def location(self) -> str | None:
        """Get cached location name if available.

        Use get_location() to fetch from device.

        Returns:
            Location name or None if never fetched.
        """
        if self._state is not None:
            return self._state.location_name
        elif self._location is not None:
            return self._location.label
        return None

    @property
    def group(self) -> str | None:
        """Get cached group name if available.

        Use get_group() to fetch from device.

        Returns:
            Group name or None if never fetched.
        """
        if self._state is not None:
            return self._state.group_name
        elif self._group is not None:
            return self._group.label
        return None

    @property
    def model(self) -> str | None:
        """Get LIFX friendly model name if available.

        Returns:
            Model string from product registry.
        """
        if self._state is not None:
            return self._state.model
        elif self.capabilities is not None:
            return self.capabilities.name
        return None

    @property
    def mac_address(self) -> str | None:
        """Get cached MAC address if available.

        Use get_host_firmware() to calculate MAC address from device firmware.

        Returns:
            MAC address in colon-separated format (e.g., "d0:73:d5:01:02:03"),
            or None if not yet calculated.
        """
        if self._state is not None:
            return self._state.mac_address
        elif self._mac_address is not None:
            return self._mac_address
        return None

    def __repr__(self) -> str:
        """String representation of device."""
        return f"Device(serial={self.serial}, ip={self.ip}, port={self.port})"
