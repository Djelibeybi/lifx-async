"""Base packet class for LIFX protocol.

Provides generic pack/unpack functionality for all packet types.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

if TYPE_CHECKING:
    from types import ModuleType

# Lazy-cached module references to avoid circular imports at module load time.
# These modules import from each other indirectly through packets.py, so we
# defer the import to first use and cache the result at module level.
_serializer: ModuleType | None = None
_protocol_types: ModuleType | None = None


def _loggable_values(packet: Packet) -> dict[str, Any]:
    """Return the packet's field values with sensitive fields redacted."""
    values = asdict(packet)
    for field_item in packet._fields:
        if field_item.get("sensitive"):
            name = packet._protocol_to_python_name(field_item["name"])
            values[name] = "<redacted>"
    return values


def _get_serializer() -> ModuleType:
    """Get the serializer module, importing on first use."""
    global _serializer  # noqa: PLW0603
    if _serializer is None:
        from lifx.protocol import serializer

        _serializer = serializer
    return _serializer


def _get_protocol_types() -> ModuleType:
    """Get the protocol_types module, importing on first use."""
    global _protocol_types  # noqa: PLW0603
    if _protocol_types is None:
        from lifx.protocol import protocol_types

        _protocol_types = protocol_types
    return _protocol_types


_ARRAY_PATTERN = re.compile(r"\[(\d+)\](.+)")
_PASCAL_TO_SNAKE = re.compile(r"(?<!^)(?=[A-Z])")

_LOGGER = logging.getLogger(__name__)


def is_label_field(name: str) -> bool:
    """Return True for a field ``Packet.unpack()`` decodes from bytes to str.

    The protocol generator types these fields as ``str`` on State packets, so
    the rule lives here once for both.
    """
    return name == "label" or name.endswith("_label")


def _encode_label(label: str, size_bytes: int) -> bytes:
    """Encode a decoded label back to UTF-8 for a ``size_bytes`` field.

    An overlong label is cut at the last whole character that fits, so the
    packed bytes still decode the way ``Packet.unpack()`` reads them.
    """
    encoded = label.encode("utf-8")
    if len(encoded) <= size_bytes:
        return encoded
    return encoded[:size_bytes].decode("utf-8", errors="ignore").encode("utf-8")


def _enum_class(type_name: str) -> type[IntEnum] | None:
    """Return the generated IntEnum named ``type_name``, or None for a struct.

    Every enum in ``protocol_types`` is derived from IntEnum and every field
    structure is a plain dataclass, so the base class alone tells the two
    apart. Looking the name up rather than keeping a hand-maintained list
    means a newly generated enum is recognised without touching this module.
    """
    candidate = getattr(_get_protocol_types(), type_name, None)
    if isinstance(candidate, type) and issubclass(candidate, IntEnum):
        return candidate
    return None


def _coerce_enum(enum_class: type, raw: int) -> Any:
    """Coerce a raw integer to an enum member, tolerating unknown values.

    LIFX devices running firmware newer than the bundled protocol
    specification can report enum values this library does not yet define.
    The protocol's
    guidance is to ignore unrecognised values rather than fail, so we fall
    back to the raw integer instead of raising ``ValueError``. Equality
    comparisons against known members (e.g. ``service == DeviceService.UDP``)
    still behave correctly because the enums are ``IntEnum``, and the raw
    integer round-trips back to the wire unchanged when packed.
    """
    try:
        return enum_class(raw)
    except ValueError:
        _LOGGER.debug(
            "Unknown %s value %d; preserving raw integer", enum_class.__name__, raw
        )
        return raw


@dataclass
class Packet:
    """Base class for all LIFX protocol packets.

    Each packet subclass defines:

    - PKT_TYPE: ClassVar[int] - The packet type number
    - _fields: ClassVar[list[dict]] - Field metadata from protocol.yml
    - Actual field attributes as dataclass fields
    """

    PKT_TYPE: ClassVar[int]
    # Packet types that answer this request besides STATE_TYPE
    _other_reply_types: ClassVar[tuple[int, ...]] = ()
    _fields: ClassVar[list[dict[str, Any]]]
    _field_info: ClassVar[list[tuple[str, str, int]] | None] = None

    @property
    def as_dict(self) -> dict[str, Any]:
        """Return packet as dictionary."""
        return asdict(self)

    def pack(self) -> bytes:
        """Pack packet to bytes using field metadata.

        Returns:
            Packed bytes ready to send in a LIFX message payload
        """
        serializer = _get_serializer()

        result = b""

        for field_item in self._fields:
            # Handle reserved fields (no name)
            if "name" not in field_item:
                size_bytes = field_item.get("size_bytes", 0)
                result += serializer.pack_reserved(size_bytes)
                continue

            # Get field value from instance
            field_name = self._protocol_to_python_name(field_item["name"])
            value = getattr(self, field_name)

            # Pack based on type
            field_type = field_item["type"]
            size_bytes = field_item.get("size_bytes", 0)
            result += self._pack_field_value(value, field_type, size_bytes)

        return result

    @classmethod
    def unpack(cls, data: bytes, offset: int = 0) -> Packet:
        """Unpack packet from bytes using field metadata.

        Args:
            data: Bytes to unpack from
            offset: Offset in bytes to start unpacking

        Returns:
            Packet instance with label fields decoded to strings
        """
        packet, _ = cls._unpack_internal(data, offset)

        # Decode label fields from bytes to string in-place
        # This ensures all State packets have human-readable labels
        cls._decode_labels_inplace(packet)

        # Log packet values after unpacking and decoding labels.
        # Guard asdict() behind isEnabledFor() to avoid deep-copying the
        # entire packet on every unpack when debug logging is inactive.
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                {
                    "class": "Packet",
                    "method": "unpack",
                    "packet_type": type(packet).__name__,
                    "values": _loggable_values(packet),
                }
            )

        return packet

    @classmethod
    def _compute_field_info(cls) -> list[tuple[str, str, int]]:
        """Pre-compute parsed field metadata for faster unpacking.

        This optimization caches the parsing of field metadata to avoid
        repeated dictionary lookups and name conversions during unpacking.

        Returns:
            List of tuples: (field_name, field_type, size_bytes)
            Reserved fields have empty string as field_name
        """
        info: list[tuple[str, str, int]] = []

        for field_item in cls._fields:
            size_bytes = field_item.get("size_bytes", 0)

            # Handle reserved fields (no name)
            if "name" not in field_item:
                info.append(("", "", size_bytes))
                continue

            # Regular field
            field_name = cls._protocol_to_python_name(field_item["name"])
            field_type = field_item["type"]
            info.append((field_name, field_type, size_bytes))

        return info

    @classmethod
    def _unpack_internal(cls, data: bytes, offset: int) -> tuple[Packet, int]:
        """Internal method for unpacking packets with offset tracking.

        This method handles the recursion needed for nested structures.

        Args:
            data: Bytes to unpack from
            offset: Offset in bytes to start unpacking

        Returns:
            Tuple of (packet_instance, new_offset)
        """
        # Pre-compute field info on first use (lazy initialization)
        if cls._field_info is None:
            cls._field_info = cls._compute_field_info()

        current_offset = offset
        field_values: dict[str, Any] = {}

        for field_name, field_type, size_bytes in cls._field_info:
            # Handle reserved fields (empty name)
            if not field_name:
                current_offset += size_bytes
                continue

            # Unpack field value
            value, current_offset = cls._unpack_field_value(
                data, field_type, size_bytes, current_offset
            )
            field_values[field_name] = value

        return cls(**field_values), current_offset

    @staticmethod
    def _protocol_to_python_name(name: str) -> str:
        """Convert protocol name (PascalCase) to Python name (snake_case)."""
        snake = _PASCAL_TO_SNAKE.sub("_", name)
        return snake.lower()

    def _pack_field_value(self, value: Any, field_type: str, size_bytes: int) -> bytes:
        """Pack a single field value based on its type."""
        serializer = _get_serializer()

        # Parse field type
        base_type, array_count, is_nested = self._parse_field_type(field_type)

        # An enum field packs as its integer value
        is_enum = is_nested and _enum_class(base_type) is not None

        # Handle different field types
        if array_count:
            if is_enum:
                # Array of enums
                result = b""
                for item in value:
                    result += serializer.pack_value(int(item), "uint8")
                return result
            elif is_nested:
                # Array of nested structures
                result = b""
                for item in value:
                    result += item.pack()
                return result
            elif base_type in ("uint8", "byte"):
                # Byte array. State packets type their labels as str, the
                # type unpack() decodes them to, so encode one back here.
                if isinstance(value, str):
                    value = _encode_label(value, size_bytes)
                return serializer.pack_bytes(value, size_bytes)
            else:
                # Array of primitives
                return serializer.pack_array(value, base_type, array_count)
        elif is_enum:
            # Single enum
            return serializer.pack_value(int(value), "uint8")
        elif is_nested:
            # Nested structure
            return value.pack()
        else:
            # Primitive type
            return serializer.pack_value(value, base_type)

    @classmethod
    def _unpack_field_value(
        cls, data: bytes, field_type: str, size_bytes: int, offset: int
    ) -> tuple[Any, int]:
        """Unpack a single field value based on its type."""
        serializer = _get_serializer()
        protocol_types = _get_protocol_types()

        # Parse field type
        base_type, array_count, is_nested = cls._parse_field_type(field_type)

        # An enum field unpacks from its integer value
        enum_class = _enum_class(base_type) if is_nested else None
        is_enum = enum_class is not None

        # Handle different field types
        if array_count:
            if is_enum:
                # Array of enums
                result = []
                current_offset = offset
                for _ in range(array_count):
                    item_raw, current_offset = serializer.unpack_value(
                        data, "uint8", current_offset
                    )
                    result.append(_coerce_enum(enum_class, item_raw))
                return result, current_offset
            elif is_nested:
                # Array of nested structures
                struct_class = getattr(protocol_types, base_type)
                result = []
                current_offset = offset
                for _ in range(array_count):
                    # Check if it's a Packet subclass or protocol_types class
                    if issubclass(struct_class, cls):
                        item, current_offset = struct_class._unpack_internal(
                            data, current_offset
                        )
                    else:
                        # struct_class returns tuple[T, int]
                        item, current_offset = struct_class.unpack(data, current_offset)  # type: ignore[misc]
                    result.append(item)
                return result, current_offset
            elif base_type in ("uint8", "byte"):
                # Byte array
                return serializer.unpack_bytes(data, size_bytes, offset)
            else:
                # Array of primitives
                return serializer.unpack_array(data, base_type, array_count, offset)
        elif is_enum:
            # Single enum
            value_raw, new_offset = serializer.unpack_value(data, "uint8", offset)
            return _coerce_enum(enum_class, value_raw), new_offset
        elif is_nested:
            # Nested structure
            struct_class = getattr(protocol_types, base_type)
            # Check if it's a Packet subclass or protocol_types class
            if issubclass(struct_class, cls):
                return struct_class._unpack_internal(data, offset)
            else:
                return struct_class.unpack(data, offset)
        else:
            # Primitive type
            return serializer.unpack_value(data, base_type, offset)

    @staticmethod
    def _decode_labels_inplace(packet: object) -> None:
        """Decode label fields from bytes to string in-place.

        Automatically finds and decodes any field named 'label' or ending with '_label'
        for all State packets. This ensures human-readable labels in all contexts.

        Args:
            packet: Packet instance to process (modified in-place)
        """
        from dataclasses import fields, is_dataclass

        if not is_dataclass(packet):
            return

        for field_info in fields(packet):
            # Check if this looks like a label field
            if is_label_field(field_info.name):
                value = getattr(packet, field_info.name)
                if isinstance(value, bytes):
                    # Decode: strip null terminator, decode UTF-8
                    decoded = value.rstrip(b"\x00").decode("utf-8")
                    # Use object.__setattr__ to bypass frozen dataclass if needed
                    object.__setattr__(packet, field_info.name, decoded)

    @staticmethod
    def _parse_field_type(field_type: str) -> tuple[str, int | None, bool]:
        """Parse a field type string.

        Args:
            field_type: Field type (e.g., 'uint16', '[32]uint8', '<HSBK>')

        Returns:
            Tuple of (base_type, array_count, is_nested)
        """
        # Check for array: [N]type
        array_match = _ARRAY_PATTERN.match(field_type)
        if array_match:
            count = int(array_match.group(1))
            inner_type = array_match.group(2)
            # Check if inner type is nested
            if inner_type.startswith("<") and inner_type.endswith(">"):
                return inner_type[1:-1], count, True
            return inner_type, count, False

        # Check for nested structure: <Type>
        if field_type.startswith("<") and field_type.endswith(">"):
            return field_type[1:-1], None, True

        # Simple type
        return field_type, None, False


_ResponseT_co = TypeVar("_ResponseT_co", bound=Packet, covariant=True)


@dataclass
class GetPacket(Packet, Generic[_ResponseT_co]):
    """Base class for Get packets whose StateUnhandled reply raises.

    ``DeviceConnection.request()`` resolves a Get answered by ``R`` to ``R``,
    and raises ``LifxUnsupportedCommandError`` if the device answers
    ``StateUnhandled`` instead. The parameter exists only for type checkers;
    the runtime pairing is ``STATE_TYPE``.
    """


@dataclass
class CapabilityGetPacket(Packet, Generic[_ResponseT_co]):
    """Base class for Get packets whose StateUnhandled reply reaches the caller.

    ``DeviceConnection.request()`` resolves a Get answered by ``R`` to
    ``R | Device.StateUnhandled``, because a device without the capability
    answers with ``StateUnhandled`` and the caller decides what that means.
    The protocol generator's ``CAPABILITY_GETS`` lists these packets.
    """


@dataclass
class SetPacket(Packet):
    """Base class for Set packets, which a device acknowledges.

    ``DeviceConnection.request()`` resolves a Set to ``Literal[True]`` on
    acknowledgement, and raises ``LifxUnsupportedCommandError`` when the
    device answers ``StateUnhandled``.
    """


@dataclass
class RequestPacket(Packet, Generic[_ResponseT_co]):
    """Base class for request packets answered only by ``R`` (the Echo request).

    ``DeviceConnection.request()`` resolves one of these to ``R`` itself.
    """
