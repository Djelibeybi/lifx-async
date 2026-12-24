"""Tests for protocol code generator."""

from pathlib import Path
from typing import cast
from unittest.mock import mock_open, patch

import pytest

from lifx._upstream import UpstreamCommit
from lifx.protocol import packets
from lifx.protocol.generator import (
    TypeRegistry,
    apply_firmware_effect_enum_quirk,
    apply_wifi_access_point_quirk,
    camel_to_snake_upper,
    convert_type_to_python,
    extract_packets_as_fields,
    format_generated_files,
    format_long_import,
    format_long_list,
    generate_enum_code,
    generate_field_code,
    generate_nested_packet_code,
    generate_open_enum_missing,
    generate_pack_method,
    generate_packets_file,
    generate_types_file,
    generate_unpack_method,
    parse_field_type,
    to_snake_case,
    validate_protocol_spec,
)
from lifx.protocol.generator import (
    main as generator_main,
)
from lifx.protocol.packets import PACKET_REGISTRY, get_packet_class
from lifx.protocol.protocol_types import (
    FIELD_MAPPINGS,
    DeviceStateHostFirmware,
    DeviceStateVersion,
    LightHsbk,
    LightWaveform,
)


class TestToSnakeCase:
    """Test PascalCase to snake_case conversion."""

    def test_pascal_case(self):
        """Test conversion of PascalCase."""
        assert to_snake_case("LightWaveform") == "light_waveform"
        assert to_snake_case("DeviceStateVersion") == "device_state_version"

    def test_camel_case(self):
        """Test conversion of camelCase."""
        assert to_snake_case("buttonAction") == "button_action"

    def test_single_word(self):
        """Test single word conversion."""
        assert to_snake_case("Button") == "button"

    def test_already_lowercase(self):
        """Test already lowercase string."""
        assert to_snake_case("button") == "button"


class TestCamelToSnakeUpper:
    """Test CamelCase to UPPER_SNAKE_CASE conversion."""

    def test_camel_case(self):
        """Test conversion of CamelCase."""
        assert camel_to_snake_upper("LightWaveform") == "LIGHT_WAVEFORM"
        assert camel_to_snake_upper("DeviceService") == "DEVICE_SERVICE"

    def test_single_word(self):
        """Test single word conversion."""
        assert camel_to_snake_upper("Light") == "LIGHT"


class TestParseFieldType:
    """Test field type parsing."""

    def test_simple_type(self):
        """Test simple type parsing."""
        base, count, nested = parse_field_type("uint16")
        assert base == "uint16"
        assert count is None
        assert nested is False

    def test_array_type(self):
        """Test array type parsing."""
        base, count, nested = parse_field_type("[8]uint16")
        assert base == "uint16"
        assert count == 8
        assert nested is False

    def test_nested_type(self):
        """Test nested type parsing."""
        base, count, nested = parse_field_type("<LightWaveform>")
        assert base == "LightWaveform"
        assert count is None
        assert nested is True

    def test_array_of_nested(self):
        """Test array of nested type parsing."""
        base, count, nested = parse_field_type("[8]<LightHsbk>")
        assert base == "LightHsbk"
        assert count == 8
        assert nested is True


class TestConvertTypeToPython:
    """Test protocol type to Python type conversion."""

    def test_uint_types(self):
        """Test unsigned integer type conversion."""
        assert convert_type_to_python("uint8") == "int"
        assert convert_type_to_python("uint16") == "int"
        assert convert_type_to_python("uint32") == "int"
        assert convert_type_to_python("uint64") == "int"

    def test_int_types(self):
        """Test signed integer type conversion."""
        assert convert_type_to_python("int8") == "int"
        assert convert_type_to_python("int16") == "int"
        assert convert_type_to_python("int32") == "int"
        assert convert_type_to_python("int64") == "int"

    def test_float_types(self):
        """Test float type conversion."""
        assert convert_type_to_python("float32") == "float"

    def test_bool_type(self):
        """Test bool type conversion."""
        assert convert_type_to_python("bool") == "bool"

    def test_byte_array(self):
        """Test byte array conversion."""
        assert convert_type_to_python("[32]byte") == "bytes"
        assert convert_type_to_python("[6]uint8") == "bytes"

    def test_nested_type(self):
        """Test nested type conversion."""
        assert convert_type_to_python("<LightWaveform>") == "LightWaveform"

    def test_array_of_nested(self):
        """Test array of nested type conversion."""
        assert convert_type_to_python("[8]<LightHsbk>") == "list[LightHsbk]"

    def test_array_of_primitives(self):
        """Test array of primitive type conversion."""
        assert convert_type_to_python("[8]uint16") == "list[int]"

    def test_with_type_aliases(self):
        """Test type conversion with aliases."""
        aliases = {"Light": "LightField"}
        assert convert_type_to_python("<Light>", aliases) == "LightField"
        assert convert_type_to_python("[8]<Light>", aliases) == "list[LightField]"


class TestFormatLongImport:
    """Test import statement formatting."""

    def test_short_import(self):
        """Test short import stays on one line."""
        items = ["Foo", "Bar"]
        result = format_long_import(items)
        assert result == "from lifx.protocol.protocol_types import Foo, Bar\n"

    def test_long_import(self):
        """Test long import splits across lines."""
        items = [
            "VeryLongTypeName1",
            "VeryLongTypeName2",
            "VeryLongTypeName3",
            "VeryLongTypeName4",
            "VeryLongTypeName5",
        ]
        result = format_long_import(items)
        assert "(\n" in result
        assert "    VeryLongTypeName1," in result
        assert ")\n" in result

    def test_empty_import(self):
        """Test empty import list."""
        result = format_long_import([])
        assert result == ""

    def test_import_with_alias(self):
        """Test import with alias."""
        items = ["Light as LightField"]
        result = format_long_import(items)
        assert "Light as LightField" in result


class TestFormatLongList:
    """Test list formatting."""

    def test_short_list(self):
        """Test short list stays on one line."""
        items = [{"name": "foo", "type": "uint8"}]
        result = format_long_list(items, max_line_length=120)
        assert "\n" not in result
        assert result == "[{'name': 'foo', 'type': 'uint8'}]"

    def test_long_list(self):
        """Test long list splits across lines."""
        items = [
            {"name": "field1", "type": "uint32", "size_bytes": 4},
            {"name": "field2", "type": "uint32", "size_bytes": 4},
        ]
        result = format_long_list(items, max_line_length=50)
        assert result.startswith("[\n")
        assert result.endswith("\n]")
        assert "    {" in result

    def test_empty_list(self):
        """Test empty list."""
        result = format_long_list([])
        assert result == "[]"


class TestExtractPacketsAsFields:
    """Test extraction of packets used as field types."""

    def test_extract_packets(self):
        """Test extracting packets that are used as fields."""
        packets = {
            "device": {
                "DeviceStateVersion": {
                    "pkt_type": 33,
                    "fields": [
                        {"name": "Vendor", "type": "uint32"},
                    ],
                },
                "DeviceStateHostFirmware": {
                    "pkt_type": 15,
                    "fields": [
                        {"name": "Build", "type": "uint64"},
                    ],
                },
            }
        }

        fields = {
            "TileStateDevice": {
                "fields": [
                    {"name": "DeviceVersion", "type": "<DeviceStateVersion>"},
                    {"name": "Firmware", "type": "<DeviceStateHostFirmware>"},
                ]
            }
        }

        result = extract_packets_as_fields(packets, fields)
        assert "DeviceStateVersion" in result
        assert "DeviceStateHostFirmware" in result
        assert result["DeviceStateVersion"]["pkt_type"] == 33
        assert result["DeviceStateHostFirmware"]["pkt_type"] == 15

    def test_no_packets_as_fields(self):
        """Test when no packets are used as fields."""
        packets = {
            "device": {
                "DeviceGetLabel": {
                    "pkt_type": 23,
                    "fields": [],
                }
            }
        }

        fields = {
            "LightHsbk": {
                "fields": [
                    {"name": "Hue", "type": "uint16"},
                ]
            }
        }

        result = extract_packets_as_fields(packets, fields)
        assert result == {}


class TestGeneratorIntegration:
    """Integration tests for the generator."""

    def test_generator_handles_packets_as_fields(self):
        """Test that generator creates types for packets used as fields."""
        # These should be defined and usable
        assert "vendor" in DeviceStateVersion.__annotations__
        assert "product" in DeviceStateVersion.__annotations__
        assert "build" in DeviceStateHostFirmware.__annotations__
        assert "version_minor" in DeviceStateHostFirmware.__annotations__

    def test_no_import_collisions(self):
        """Test that import collisions are resolved."""
        # Light category class should exist
        assert hasattr(packets, "Light")
        # And it should have nested packet classes
        assert hasattr(packets.Light, "GetColor")
        assert hasattr(packets.Light, "SetColor")

    def test_generated_code_compiles(self):
        """Test that generated code compiles without errors."""
        # Verify critical structures exist
        assert PACKET_REGISTRY is not None
        assert FIELD_MAPPINGS is not None
        assert get_packet_class is not None
        assert LightHsbk is not None
        assert LightWaveform is not None


class TestTypeRegistry:
    """Test TypeRegistry for validation."""

    def test_register_and_check_enum(self):
        """Test enum registration and checking."""
        registry = TypeRegistry()
        registry.register_enum("MyEnum")

        assert registry.is_enum("MyEnum")
        assert registry.has_type("MyEnum")
        assert not registry.is_enum("OtherEnum")

    def test_register_and_check_field(self):
        """Test field registration and checking."""
        registry = TypeRegistry()
        registry.register_field("MyField")

        assert registry.has_type("MyField")
        assert not registry.is_enum("MyField")

    def test_register_and_check_packet(self):
        """Test packet registration and checking."""
        registry = TypeRegistry()
        registry.register_packet("MyPacket")

        assert registry.has_type("MyPacket")
        assert not registry.is_enum("MyPacket")

    def test_register_and_check_union(self):
        """Test union registration and checking."""
        registry = TypeRegistry()
        registry.register_union("MyUnion")

        assert registry.has_type("MyUnion")
        assert not registry.is_enum("MyUnion")

    def test_basic_types_are_known(self):
        """Test that basic types are pre-registered."""
        registry = TypeRegistry()

        assert registry.has_type("uint8")
        assert registry.has_type("uint16")
        assert registry.has_type("uint32")
        assert registry.has_type("uint64")
        assert registry.has_type("int8")
        assert registry.has_type("float32")
        assert registry.has_type("bool")
        assert registry.has_type("byte")

    def test_unknown_type(self):
        """Test that unknown types return False."""
        registry = TypeRegistry()

        assert not registry.has_type("UnknownType")

    def test_get_all_types(self):
        """Test getting all types."""
        registry = TypeRegistry()
        registry.register_enum("Enum1")
        registry.register_field("Field1")
        registry.register_packet("Packet1")

        all_types = registry.get_all_types()
        assert "Enum1" in all_types
        assert "Field1" in all_types
        assert "Packet1" in all_types
        assert "uint8" in all_types


class TestValidateProtocolSpec:
    """Test protocol specification validation."""

    def test_valid_protocol(self):
        """Test validation of a valid protocol."""
        protocol = {
            "enums": {"MyEnum": {"values": [{"name": "VALUE1", "value": 1}]}},
            "fields": {
                "MyField": {
                    "fields": [
                        {"name": "Field1", "type": "uint16"},
                        {"name": "Field2", "type": "<MyEnum>"},
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {
                "device": {
                    "DeviceGet": {
                        "pkt_type": 1,
                        "fields": [
                            {"name": "Value", "type": "<MyField>"},
                        ],
                    },
                    "DeviceState": {"pkt_type": 3, "fields": []},
                }
            },
        }

        errors = validate_protocol_spec(protocol)
        assert errors == []

    def test_missing_enum_type(self):
        """Test detection of missing enum type."""
        protocol = {
            "enums": {},
            "fields": {
                "MyField": {
                    "fields": [
                        {"name": "Field1", "type": "<UnknownEnum>"},
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "UnknownEnum" in errors[0]
        assert "fields.MyField.Field1" in errors[0]

    def test_missing_field_type(self):
        """Test detection of missing field type."""
        protocol = {
            "enums": {},
            "fields": {},
            "compound_fields": {},
            "unions": {},
            "packets": {
                "device": {
                    "DeviceSet": {
                        "pkt_type": 1,
                        "fields": [
                            {"name": "Value", "type": "<UnknownField>"},
                        ],
                    }
                }
            },
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "UnknownField" in errors[0]

    def test_missing_nested_array_type(self):
        """Test detection of missing type in array."""
        protocol = {
            "enums": {},
            "fields": {
                "MyField": {
                    "fields": [
                        {"name": "Items", "type": "[8]<MissingType>"},
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "MissingType" in errors[0]

    def test_basic_types_are_valid(self):
        """Test that basic types don't cause validation errors."""
        protocol = {
            "enums": {},
            "fields": {
                "MyField": {
                    "fields": [
                        {"name": "A", "type": "uint8"},
                        {"name": "B", "type": "uint16"},
                        {"name": "C", "type": "uint32"},
                        {"name": "D", "type": "float32"},
                        {"name": "E", "type": "bool"},
                        {"name": "F", "type": "[8]byte"},
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert errors == []

    def test_compound_fields_validation(self):
        """Test validation of compound fields."""
        protocol = {
            "enums": {},
            "fields": {},
            "compound_fields": {
                "CompoundField": {
                    "fields": [
                        {"name": "Value", "type": "<UnknownType>"},
                    ]
                }
            },
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "UnknownType" in errors[0]
        assert "compound_fields.CompoundField" in errors[0]

    def test_unions_validation(self):
        """Test validation of unions."""
        protocol = {
            "enums": {},
            "fields": {},
            "compound_fields": {},
            "unions": {
                "MyUnion": {
                    "fields": [
                        {"name": "Option1", "type": "<MissingType>"},
                    ]
                }
            },
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "MissingType" in errors[0]
        assert "unions.MyUnion" in errors[0]

    def test_multiple_errors(self):
        """Test detection of multiple validation errors."""
        protocol = {
            "enums": {},
            "fields": {
                "Field1": {
                    "fields": [
                        {"name": "A", "type": "<MissingA>"},
                        {"name": "B", "type": "<MissingB>"},
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 2


class TestGenerateEnumCode:
    """Test enum code generation."""

    def test_generate_simple_enum(self):
        """Test generating a simple enum."""
        enums = {
            "MyEnum": {
                "type": "uint8",
                "values": [
                    {"name": "MY_ENUM_VALUE1", "value": 1},
                    {"name": "MY_ENUM_VALUE2", "value": 2},
                ],
            }
        }

        code = generate_enum_code(enums)
        assert "class MyEnum(IntEnum):" in code
        assert "VALUE1 = 1" in code
        assert "VALUE2 = 2" in code

    def test_generate_closed_enum_has_no_missing_hook(self):
        """An enum outside OPEN_ENUMS still raises on an unknown value."""
        enums = {
            "MyEnum": {
                "type": "uint8",
                "values": [{"name": "MY_ENUM_VALUE1", "value": 1}],
            }
        }

        assert "_missing_" not in generate_enum_code(enums)

    def test_generate_open_enum_bounds_missing_hook_by_wire_type(self):
        """An enum in OPEN_ENUMS gets a _missing_ hook bounded by its type."""
        enums = {
            "TileEffectSkyType": {
                "type": "uint8",
                "values": [{"name": "TILE_EFFECT_SKY_TYPE_SUNRISE", "value": 0}],
            }
        }

        code = generate_enum_code(enums)

        assert "def _missing_(cls, value: object) -> TileEffectSkyType | None:" in code
        assert "0 <= value <= 0xff" in code

    def test_firmware_effect_quirk_types_enum_as_uint8(self):
        """The merged FirmwareEffect enum carries the uint8 wire type."""
        enums, _, _ = apply_firmware_effect_enum_quirk({}, {}, {})

        firmware_effect = enums["FirmwareEffect"]
        assert firmware_effect["type"] == "uint8"
        assert {"name": "COLOR_SWEEP", "value": 6} in firmware_effect["values"]
        assert "0 <= value <= 0xff" in generate_enum_code(enums)

    def test_open_enum_missing_hook_defaults_to_uint32_bound(self):
        """A definition without a wire type falls back to the uint32 range."""
        assert "0 <= value <= 0xffffffff" in "\n".join(
            generate_open_enum_missing("MyEnum", None)
        )

    def test_generate_enum_without_prefix(self):
        """Test enum generation when values don't have common prefix."""
        enums = {
            "Status": {
                "type": "uint8",
                "values": [
                    {"name": "OK", "value": 0},
                    {"name": "ERROR", "value": 1},
                ],
            }
        }

        code = generate_enum_code(enums)
        assert "OK = 0" in code
        assert "ERROR = 1" in code

    def test_generate_enum_with_reserved(self):
        """Test enum generation with reserved values - should be suppressed."""
        enums = {
            "MyEnum": {
                "type": "uint8",
                "values": [
                    {"name": "MY_ENUM_VALUE1", "value": 1},
                    {"name": "RESERVED", "value": 2},
                    {"name": "RESERVED", "value": 3},
                ],
            }
        }

        code = generate_enum_code(enums)
        # Reserved values should be suppressed
        assert "RESERVED" not in code
        assert "VALUE1 = 1" in code

    def test_generate_enum_strips_shared_prefix_that_differs_from_name(self):
        """A shared prefix is stripped even when it is not the enum name."""
        enums = {
            "ThreadRoutingRole": {
                "type": "uint8",
                "values": [
                    {"name": "DEVICE_THREAD_ROLE_UNSPECIFIED", "value": 0},
                    {"name": "DEVICE_THREAD_ROLE_LEADER", "value": 6},
                ],
            }
        }

        code = generate_enum_code(enums)

        assert "    UNSPECIFIED = 0" in code
        assert "    LEADER = 6" in code
        assert "DEVICE_THREAD_ROLE" not in code

    def test_generate_enum_keeps_prefix_that_would_empty_a_member(self):
        """A shared prefix is not stripped when one member is only the prefix."""
        enums = {
            "Mode": {
                "type": "uint8",
                "values": [
                    {"name": "FAST", "value": 0},
                    {"name": "FAST_ER", "value": 1},
                ],
            }
        }

        code = generate_enum_code(enums)

        assert "    FAST = 0" in code
        assert "    FAST_ER = 1" in code


class TestGenerateFieldCode:
    """Test field code generation."""

    def test_generate_simple_field(self):
        """Test generating a simple field structure."""
        fields = {
            "MyField": {
                "fields": [
                    {"name": "Value", "type": "uint16", "size_bytes": 2},
                ]
            }
        }

        code, mappings = generate_field_code(fields)
        assert "class MyField:" in code
        assert "value: int" in code
        assert "MyField" in mappings
        assert mappings["MyField"]["value"] == "Value"

    def test_generate_field_with_nested_type(self):
        """Test generating field with nested type."""
        fields = {
            "Outer": {
                "fields": [
                    {"name": "Inner", "type": "<InnerType>"},
                ]
            }
        }

        code, mappings = generate_field_code(fields)
        assert "inner: InnerType" in code

    def test_generate_field_with_array(self):
        """Test generating field with array."""
        fields = {
            "ArrayField": {
                "fields": [
                    {"name": "Values", "type": "[8]uint16"},
                ]
            }
        }

        code, mappings = generate_field_code(fields)
        assert "values: list[int]" in code

    def test_generate_field_with_bytes(self):
        """Test generating field with byte array."""
        fields = {
            "ByteField": {
                "fields": [
                    {"name": "Data", "type": "[32]byte", "size_bytes": 32},
                ]
            }
        }

        code, mappings = generate_field_code(fields)
        assert "data: bytes" in code


class TestGeneratePackUnpackMethods:
    """Test pack/unpack method generation."""

    def test_generate_pack_method_simple(self):
        """Test generating pack method for simple fields."""
        fields_data = [
            {"name": "Value", "type": "uint16", "size_bytes": 2},
        ]

        code = generate_pack_method(fields_data, "field")
        assert "def pack(self) -> bytes:" in code
        assert 'result = b""' in code
        assert "serializer.pack_value" in code

    def test_generate_pack_method_with_reserved(self):
        """Test generating pack method with reserved fields."""
        fields_data = [
            {"name": "Value", "type": "uint16"},
            {"size_bytes": 2},  # Reserved field (no name)
        ]

        code = generate_pack_method(fields_data, "field")
        assert "serializer.pack_reserved(2)" in code

    def test_generate_pack_method_with_enum(self):
        """Test generating pack method with enum types."""
        fields_data = [
            {"name": "Waveform", "type": "<LightWaveform>"},
        ]
        enum_types = {"LightWaveform"}

        code = generate_pack_method(fields_data, "field", enum_types)
        assert "int(self.waveform)" in code
        assert "(enum)" in code

    def test_generate_pack_method_with_enum_array(self):
        """Test generating pack method with enum array."""
        fields_data = [
            {"name": "Values", "type": "[8]<LightWaveform>"},
        ]
        enum_types = {"LightWaveform"}

        code = generate_pack_method(fields_data, "field", enum_types)
        assert "for item in self.values:" in code
        assert "int(item)" in code

    def test_generate_pack_method_with_nested_struct(self):
        """Test generating pack method with nested structure."""
        fields_data = [
            {"name": "Color", "type": "<HSBK>"},
        ]

        code = generate_pack_method(fields_data, "field", set())
        assert "self.color.pack()" in code

    def test_generate_pack_method_with_nested_array(self):
        """Test generating pack method with nested structure array."""
        fields_data = [
            {"name": "Colors", "type": "[8]<HSBK>"},
        ]

        code = generate_pack_method(fields_data, "field", set())
        assert "for item in self.colors:" in code
        assert "item.pack()" in code

    def test_generate_unpack_method_simple(self):
        """Test generating unpack method for simple fields."""
        fields_data = [
            {"name": "Value", "type": "uint16", "size_bytes": 2},
        ]

        code = generate_unpack_method("MyField", fields_data, "field")
        assert "def unpack(cls, data: bytes, offset: int = 0)" in code
        assert "serializer.unpack_value" in code
        assert "return cls(" in code

    def test_generate_unpack_method_with_reserved(self):
        """Test generating unpack method with reserved fields."""
        fields_data = [
            {"name": "Value", "type": "uint16"},
            {"size_bytes": 4},  # Reserved field
        ]

        code = generate_unpack_method("MyField", fields_data, "field")
        assert "current_offset += 4" in code
        assert "Skip reserved" in code

    def test_generate_unpack_method_with_enum(self):
        """Test generating unpack method with enum types."""
        fields_data = [
            {"name": "Waveform", "type": "<LightWaveform>"},
        ]
        enum_types = {"LightWaveform"}

        code = generate_unpack_method("MyField", fields_data, "field", enum_types)
        assert "LightWaveform(waveform_raw)" in code

    def test_generate_unpack_method_with_enum_array(self):
        """Test generating unpack method with enum array."""
        fields_data = [
            {"name": "Values", "type": "[8]<LightWaveform>"},
        ]
        enum_types = {"LightWaveform"}

        code = generate_unpack_method("MyField", fields_data, "field", enum_types)
        assert "for _ in range(8):" in code
        assert "LightWaveform(item_raw)" in code

    def test_generate_unpack_method_with_nested_struct(self):
        """Test generating unpack method with nested structure."""
        fields_data = [
            {"name": "Color", "type": "<HSBK>"},
        ]

        code = generate_unpack_method("MyField", fields_data, "field", set())
        assert "HSBK.unpack(data, current_offset)" in code

    def test_generate_unpack_method_with_nested_array(self):
        """Test generating unpack method with nested structure array."""
        fields_data = [
            {"name": "Colors", "type": "[8]<HSBK>"},
        ]

        code = generate_unpack_method("MyField", fields_data, "field", set())
        assert "for _ in range(8):" in code
        assert "HSBK.unpack(data, current_offset)" in code

    def test_generate_unpack_method_long_return(self):
        """Test generating unpack method with long return statement."""
        # Create many fields to force line wrapping
        fields_data = [{"name": f"Field{i}", "type": "uint16"} for i in range(10)]

        code = generate_unpack_method("MyField", fields_data, "field", set())
        # Should split across multiple lines when return statement is too long
        assert "return (" in code or "return cls(" in code


class TestGenerateNestedPacketCode:
    """Test nested packet code generation."""

    def test_generate_nested_packets(self):
        """Test generating nested packet classes."""
        packets = {
            "device": {
                "DeviceGet": {
                    "pkt_type": 2,
                    "fields": [
                        {"name": "Value", "type": "uint8"},
                    ],
                },
                "DeviceSet": {"pkt_type": 3, "fields": []},
                "DeviceState": {"pkt_type": 4, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert "class Device(Packet):" in code
        assert 'class Get(GetPacket["Device.State"]):' in code
        assert "PKT_TYPE: ClassVar[int] = 2" in code
        assert "class Set(SetPacket):" in code
        assert "class State(Packet):" in code

    def test_generate_nested_packets_multizone_category(self):
        """Test category name conversion for multi_zone."""
        packets = {
            "multi_zone": {
                "MultiZoneGet": {"pkt_type": 502, "fields": []},
                "MultiZoneState": {"pkt_type": 503, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        # Should convert multi_zone to MultiZone
        assert "class MultiZone(Packet):" in code
        assert 'class Get(GetPacket["MultiZone.State"]):' in code

    def test_generate_nested_packets_light_quirks(self):
        """Test Light category quirks (Get -> GetColor)."""
        packets = {
            "light": {
                "LightGet": {"pkt_type": 101, "fields": []},
                "LightState": {"pkt_type": 107, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert "class Light(Packet):" in code
        # Light.Get -> Light.GetColor
        assert 'class GetColor(CapabilityGetPacket["Light.StateColor"]):' in code
        # Light.State -> Light.StateColor
        assert "class StateColor(Packet):" in code

    def test_generate_nested_packets_with_type_aliases(self):
        """Test packet generation with type aliases."""
        packets = {
            "device": {
                "DeviceGet": {
                    "pkt_type": 2,
                    "fields": [
                        {"name": "Value", "type": "<Light>"},
                    ],
                },
                "DeviceState": {"pkt_type": 3, "fields": []},
            }
        }

        type_aliases = {"Light": "LightField"}
        code = generate_nested_packet_code(packets, type_aliases)
        # Should use aliased type name
        assert "LightField" in code


class TestResponseTypeBases:
    """Request packets carry their response type in a generic base."""

    def test_request_packet_uses_request_base(self):
        """XxxRequest subclasses RequestPacket parameterized by XxxResponse."""
        packets = {
            "device": {
                "DeviceEchoRequest": {"pkt_type": 58, "fields": []},
                "DeviceEchoResponse": {"pkt_type": 59, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert 'class EchoRequest(RequestPacket["Device.EchoResponse"]):' in code
        assert "STATE_TYPE: ClassVar[int] = 59" in code
        assert "class EchoResponse(Packet):" in code

    def test_get_color_zones_resolves_to_both_zone_states(self):
        """GetColorZones is answered by StateMultiZone or, for one zone, StateZone."""
        packets = {
            "multi_zone": {
                "MultiZoneGetColorZones": {"pkt_type": 502, "fields": []},
                "MultiZoneStateZone": {"pkt_type": 503, "fields": []},
                "MultiZoneStateMultiZone": {"pkt_type": 506, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert (
            "class GetColorZones("
            'CapabilityGetPacket["MultiZone.StateMultiZone | MultiZone.StateZone"]):'
        ) in code
        # The runtime pairing still names the multi-zone reply.
        assert "STATE_TYPE: ClassVar[int] = 506" in code
        assert "_other_reply_types: ClassVar[tuple[int, ...]] = (503,)" in code

    def test_universal_get_uses_get_base(self):
        """A Get outside CAPABILITY_GETS subclasses GetPacket."""
        packets = {
            "device": {
                "DeviceGetLabel": {"pkt_type": 23, "fields": []},
                "DeviceStateLabel": {"pkt_type": 25, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert 'class GetLabel(GetPacket["Device.StateLabel"]):' in code

    def test_capability_get_uses_capability_base(self):
        """A Get in CAPABILITY_GETS subclasses CapabilityGetPacket."""
        packets = {
            "light": {
                "LightGetInfrared": {"pkt_type": 120, "fields": []},
                "LightStateInfrared": {"pkt_type": 121, "fields": []},
            }
        }

        code = generate_nested_packet_code(packets)
        assert 'class GetInfrared(CapabilityGetPacket["Light.StateInfrared"]):' in code

    def test_copy_frame_buffer_uses_set_base(self):
        """CopyFrameBuffer is a SET by quirk, so it takes the Set base."""
        packets = {"tile": {"TileCopyFrameBuffer": {"pkt_type": 716, "fields": []}}}

        code = generate_nested_packet_code(packets)
        assert "class CopyFrameBuffer(SetPacket):" in code

    def test_state_label_is_typed_as_decoded_str(self):
        """unpack() decodes State labels, so they are str; Set labels stay bytes."""
        packets = {
            "device": {
                "DeviceGetLabel": {"pkt_type": 23, "fields": []},
                "DeviceSetLabel": {
                    "pkt_type": 24,
                    "fields": [{"name": "Label", "type": "[32]byte", "size_bytes": 32}],
                },
                "DeviceStateLabel": {
                    "pkt_type": 25,
                    "fields": [{"name": "Label", "type": "[32]byte", "size_bytes": 32}],
                },
            }
        }

        code = generate_nested_packet_code(packets)
        set_body, state_body = code.split("class StateLabel(Packet):")
        assert "label: bytes" in set_body
        assert "label: str" in state_body

    def test_get_without_response_raises(self):
        """A Get with no resolvable response cannot be generated."""
        packets = {"device": {"DeviceGetMissing": {"pkt_type": 2, "fields": []}}}

        with pytest.raises(ValueError, match="GetMissing"):
            generate_nested_packet_code(packets)

    def test_packets_file_imports_request_bases(self):
        """The generated packets module imports every request base."""
        code = generate_packets_file(
            {
                "device": {
                    "DeviceGetPower": {"pkt_type": 20, "fields": []},
                    "DeviceStatePower": {"pkt_type": 22, "fields": []},
                }
            },
            {},
        )
        assert (
            "from lifx.protocol.base import (\n"
            "    CapabilityGetPacket,\n"
            "    GetPacket,\n"
            "    Packet,\n"
            "    RequestPacket,\n"
            "    SetPacket,\n"
            ")" in code
        )


class TestValidateResponseTypes:
    """The validator requires a response for every Get and Request packet."""

    @staticmethod
    def _protocol(packets: dict) -> dict:
        return {
            "enums": {},
            "fields": {},
            "compound_fields": {},
            "unions": {},
            "packets": packets,
        }

    def test_get_with_state_passes(self):
        """A Get whose State exists validates, including the Light rename."""
        protocol = self._protocol(
            {
                "light": {
                    "LightGet": {"pkt_type": 101, "fields": []},
                    "LightState": {"pkt_type": 107, "fields": []},
                    "LightGetPower": {"pkt_type": 116, "fields": []},
                    "LightStatePower": {"pkt_type": 118, "fields": []},
                }
            }
        )

        assert validate_protocol_spec(protocol) == []

    def test_get_without_response_fails(self):
        """A Get with no matching State is a validation error."""
        protocol = self._protocol(
            {"device": {"DeviceGetMissing": {"pkt_type": 2, "fields": []}}}
        )

        errors = validate_protocol_spec(protocol)
        assert errors == [
            "packets.device.DeviceGetMissing: no response packet Device.StateMissing"
        ]

    def test_request_without_response_fails(self):
        """A Request with no matching Response is a validation error."""
        protocol = self._protocol(
            {"device": {"DeviceEchoRequest": {"pkt_type": 58, "fields": []}}}
        )

        errors = validate_protocol_spec(protocol)
        assert errors == [
            "packets.device.DeviceEchoRequest: no response packet Device.EchoResponse"
        ]

    def test_get_color_zones_needs_both_states(self):
        """Both GetColorZones replies must exist, not only the name-paired one."""
        protocol = self._protocol(
            {
                "multi_zone": {
                    "MultiZoneGetColorZones": {"pkt_type": 502, "fields": []},
                    "MultiZoneStateMultiZone": {"pkt_type": 506, "fields": []},
                }
            }
        )

        errors = validate_protocol_spec(protocol)
        assert errors == [
            "packets.multi_zone.MultiZoneGetColorZones: no response packet "
            "MultiZone.StateZone"
        ]


class TestGenerateTypesFile:
    """Test types file generation."""

    def test_generate_types_file_basic(self):
        """Test generating basic types file."""
        enums = {
            "MyEnum": {"type": "uint8", "values": [{"name": "VALUE1", "value": 1}]}
        }
        fields = {"MyField": {"fields": [{"name": "Value", "type": "uint16"}]}}

        code = generate_types_file(enums, fields)
        assert "class MyEnum(IntEnum):" in code
        assert "class MyField:" in code
        assert "FIELD_MAPPINGS" in code
        assert "DO NOT EDIT THIS FILE MANUALLY" in code

    def test_generate_types_file_with_compound_fields(self):
        """Test types file with compound fields."""
        enums = {}
        fields = {}
        compound_fields = {
            "CompoundField": {"fields": [{"name": "Value", "type": "uint32"}]}
        }

        code = generate_types_file(enums, fields, compound_fields=compound_fields)
        assert "class CompoundField:" in code

    def test_generate_types_file_with_unions(self):
        """Test types file with unions."""
        enums = {}
        fields = {}
        unions = {
            "MyUnion": {
                "comment": "Union of different types",
                "size_bytes": 16,
                "fields": [],
            }
        }

        code = generate_types_file(enums, fields, unions=unions)
        assert "class MyUnion:" in code


class TestGeneratePacketsFile:
    """Test packets file generation."""

    def test_generate_packets_file_basic(self):
        """Test generating basic packets file."""
        packets = {
            "device": {
                "DeviceGet": {"pkt_type": 2, "fields": []},
                "DeviceState": {"pkt_type": 3, "fields": []},
            }
        }
        fields = {}

        code = generate_packets_file(packets, fields)
        assert "class Device(Packet):" in code
        assert "PACKET_REGISTRY" in code
        assert "def get_packet_class" in code
        assert "DO NOT EDIT THIS FILE MANUALLY" in code

    def test_generate_packets_file_with_imports(self):
        """Test packets file with field imports."""
        packets = {
            "light": {
                "LightSetColor": {
                    "pkt_type": 102,
                    "fields": [{"name": "Color", "type": "<LightHsbk>"}],
                }
            }
        }
        fields = {"LightHsbk": {"fields": [{"name": "Hue", "type": "uint16"}]}}

        code = generate_packets_file(packets, fields)
        # Should import LightHsbk
        assert "from lifx.protocol.protocol_types import" in code

    def test_generate_packets_file_with_collision_avoidance(self):
        """Test packets file handles name collisions."""
        packets = {
            "light": {
                "LightSetColor": {
                    "pkt_type": 102,
                    "fields": [{"name": "Target", "type": "<Light>"}],
                }
            }
        }
        fields = {"Light": {"fields": [{"name": "Value", "type": "uint8"}]}}

        code = generate_packets_file(packets, fields)
        # Should use alias to avoid collision with Light category
        assert "Light as LightField" in code or "LightField" in code

    def test_generate_packets_file_packet_registry(self):
        """Test packet registry generation."""
        packets = {
            "device": {
                "DeviceGet": {"pkt_type": 2, "fields": []},
                "DeviceSet": {"pkt_type": 14, "fields": []},
                "DeviceState": {"pkt_type": 3, "fields": []},
            }
        }
        fields = {}

        code = generate_packets_file(packets, fields)
        # Should include both packet types in registry
        assert "2: Device.Get" in code
        assert "14: Device.Set" in code


class TestTypeRegistryAdvanced:
    """Additional TypeRegistry tests."""

    def test_type_registry_get_type_category(self):
        """Test get_type_category method if it exists."""
        registry = TypeRegistry()
        registry.register_enum("MyEnum")
        registry.register_field("MyField")
        registry.register_packet("MyPacket")
        registry.register_union("MyUnion")

        # TypeRegistry doesn't have get_type_category in current implementation
        # but we can test has_type for different categories
        assert registry.has_type("MyEnum")
        assert registry.has_type("MyField")
        assert registry.has_type("MyPacket")
        assert registry.has_type("MyUnion")


class TestValidateProtocolSpecAdvanced:
    """Additional validation tests."""

    def test_validate_handles_reserved_fields(self):
        """Test validation ignores reserved fields."""
        protocol = {
            "enums": {},
            "fields": {
                "MyField": {
                    "fields": [
                        {"name": "Value", "type": "uint16"},
                        {"size_bytes": 2},  # Reserved, no name
                    ]
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)
        assert errors == []

    def test_validate_packet_field_types(self):
        """Test validation of packet field types."""
        protocol = {
            "enums": {},
            "fields": {},
            "compound_fields": {},
            "unions": {},
            "packets": {
                "device": {
                    "DeviceSet": {
                        "pkt_type": 2,
                        "fields": [{"name": "Value", "type": "<UnknownType>"}],
                    }
                }
            },
        }

        errors = validate_protocol_spec(protocol)
        assert len(errors) == 1
        assert "UnknownType" in errors[0]


class TestFormatGeneratedFiles:
    """Tests for the ruff formatting step."""

    def test_formats_generated_file_in_place(self, tmp_path: Path) -> None:
        """Test that a valid but unformatted file is rewritten."""
        target = tmp_path / "generated.py"
        target.write_text("x = {'a':1}\n")

        format_generated_files(target)

        assert target.read_text() == 'x = {"a": 1}\n'

    def test_raises_with_diagnostics_on_unparsable_output(self, tmp_path: Path) -> None:
        """Test that unparsable generated code fails loudly, not silently."""
        target = tmp_path / "broken.py"
        target.write_text("def broken(:\n")

        with pytest.raises(RuntimeError, match=r"ruff format failed"):
            format_generated_files(target)


THREAD_LINK_HEALTH_FIELDS = [
    {"name": "Rloc16", "type": "uint16", "size_bytes": 2},
    {"type": "reserved", "size_bits": 2},
    {"name": "LinkQualityIn", "type": "uint8", "size_bits": 2},
    {"name": "LinkQualityOut", "type": "uint8", "size_bits": 2},
    {"type": "reserved", "size_bits": 2},
    {"type": "reserved", "size_bytes": 1},
    {"type": "reserved", "size_bytes": 1},
    {"type": "reserved", "size_bytes": 1},
    {"name": "LinkMarginDb", "type": "uint8", "size_bytes": 1},
    {"type": "reserved", "size_bytes": 1},
]


def _exec_field_class(fields: dict[str, object], class_name: str) -> type:
    """Execute generated field code and return the named class."""
    code, _ = generate_field_code(fields)
    namespace: dict[str, object] = {}
    # The generated module starts with the same future import, so the return
    # annotations that name the class itself are not evaluated at definition
    exec(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n"
        + code,
        namespace,
    )
    return cast(type, namespace[class_name])


class TestBitFields:
    """Sub-byte fields declared with ``size_bits`` pack LSB-first into bytes."""

    def test_bit_fields_pack_lsb_first(self):
        """The first declared bit field occupies the least significant bits."""
        link_health = _exec_field_class(
            {"ThreadLinkHealth": {"fields": THREAD_LINK_HEALTH_FIELDS}},
            "ThreadLinkHealth",
        )

        packed = link_health(
            rloc16=0x1234, link_quality_in=3, link_quality_out=1, link_margin_db=45
        ).pack()

        # bits 0-1 reserved, bits 2-3 in=0b11, bits 4-5 out=0b01, bits 6-7 reserved
        assert packed == bytes([0x34, 0x12, 0b0001_1100, 0, 0, 0, 45, 0])

    def test_bit_fields_unpack_lsb_first(self):
        """Unpacking recovers each bit field from its own bit range."""
        link_health = _exec_field_class(
            {"ThreadLinkHealth": {"fields": THREAD_LINK_HEALTH_FIELDS}},
            "ThreadLinkHealth",
        )

        value, offset = link_health.unpack(
            bytes([0x34, 0x12, 0b1110_0110, 0xFF, 0xFF, 0xFF, 45, 0xFF])
        )

        assert offset == 8
        assert (value.rloc16, value.link_quality_in, value.link_quality_out) == (
            0x1234,
            1,
            2,
        )
        assert value.link_margin_db == 45

    def test_bit_field_value_is_masked_to_its_width(self):
        """A value wider than the field cannot spill into a neighbour's bits."""
        link_health = _exec_field_class(
            {"ThreadLinkHealth": {"fields": THREAD_LINK_HEALTH_FIELDS}},
            "ThreadLinkHealth",
        )

        packed = link_health(
            rloc16=0, link_quality_in=0b111, link_quality_out=0, link_margin_db=0
        ).pack()

        assert packed[2] == 0b0000_1100

    def test_bit_fields_are_plain_ints_in_the_dataclass(self):
        """A bit field is annotated like any other unsigned integer."""
        code, mappings = generate_field_code(
            {"ThreadLinkHealth": {"fields": THREAD_LINK_HEALTH_FIELDS}}
        )

        assert "    link_quality_in: int" in code
        assert mappings["ThreadLinkHealth"]["link_quality_out"] == "LinkQualityOut"

    def test_bit_run_that_is_not_whole_bytes_is_rejected(self):
        """The validator reports a bit run that does not fill whole bytes."""
        protocol = {
            "enums": {},
            "fields": {
                "Broken": {
                    "size_bytes": 1,
                    "fields": [
                        {"name": "A", "type": "uint8", "size_bits": 3},
                        {"name": "B", "type": "uint8", "size_bits": 3},
                    ],
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)

        assert len(errors) == 1
        assert "fields.Broken" in errors[0]
        assert "6 bits" in errors[0]

    def test_bit_run_ending_at_structure_end_is_rejected(self):
        """A trailing bit run short of a byte is reported too."""
        protocol = {
            "enums": {},
            "fields": {
                "Broken": {
                    "size_bytes": 2,
                    "fields": [
                        {"name": "A", "type": "uint8", "size_bytes": 1},
                        {"name": "B", "type": "uint8", "size_bits": 4},
                    ],
                }
            },
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        errors = validate_protocol_spec(protocol)

        assert len(errors) == 1
        assert "4 bits" in errors[0]

    def test_whole_byte_bit_run_is_valid(self):
        """A bit run that fills its bytes exactly produces no error."""
        protocol = {
            "enums": {},
            "fields": {"ThreadLinkHealth": {"fields": THREAD_LINK_HEALTH_FIELDS}},
            "compound_fields": {},
            "unions": {},
            "packets": {},
        }

        assert validate_protocol_spec(protocol) == []


STAMP = UpstreamCommit(
    "abc123def456abc123def456abc123def456abcd", "2026-03-04T05:06:07Z"
)


class TestUpstreamStamp:
    """Generated protocol headers name the upstream commit they came from."""

    def test_types_header_carries_commit_and_timestamp(self):
        code = generate_types_file({}, {}, upstream=STAMP)

        assert STAMP.sha in code.split('"""', 2)[1]
        assert STAMP.date in code.split('"""', 2)[1]

    def test_packets_header_carries_commit_and_timestamp(self):
        code = generate_packets_file({}, {}, upstream=STAMP)

        assert STAMP.sha in code.split('"""', 2)[1]
        assert STAMP.date in code.split('"""', 2)[1]

    def test_headers_say_unknown_without_a_lookup(self):
        assert "unknown" in generate_types_file({}, {}).split('"""', 2)[1]
        assert "unknown" in generate_packets_file({}, {}).split('"""', 2)[1]

    def test_main_stamps_both_files_with_looked_up_commit(self):
        stamps = []

        def fake_types(*args, upstream):
            stamps.append(upstream)
            return "x = 1\n"

        def fake_packets(*args, upstream):
            stamps.append(upstream)
            return "y = 1\n"

        with (
            patch("lifx.protocol.generator.download_protocol", return_value={}),
            patch(
                "lifx.protocol.generator.fetch_upstream_commit", return_value=STAMP
            ) as fetch,
            patch("lifx.protocol.generator.generate_types_file", fake_types),
            patch("lifx.protocol.generator.generate_packets_file", fake_packets),
            patch("lifx.protocol.generator.format_generated_files"),
            patch("builtins.open", mock_open()),
        ):
            generator_main()

        assert stamps == [STAMP, STAMP]
        assert fetch.call_args.args[0] == "LIFX/public-protocol"


class TestWifiAccessPointQuirk:
    """Packet 305 is injected locally because upstream does not define it."""

    @staticmethod
    def _spec(enums, packets_by_category):
        return {
            "enums": enums,
            "fields": {},
            "compound_fields": {},
            "unions": {},
            "packets": packets_by_category,
        }

    def test_adds_definitions_when_absent(self):
        """A spec without packet 305 gains the packet and both enums."""
        enums, packets_by_category = apply_wifi_access_point_quirk({}, {})

        packet = packets_by_category["wifi"]["WifiSetAccessPoint"]
        assert packet["pkt_type"] == 305
        assert packet["size_bytes"] == 98
        assert [
            (f.get("name"), f["type"], f["size_bytes"]) for f in packet["fields"]
        ] == [
            ("Interface", "<WifiInterface>", 1),
            ("Ssid", "[32]byte", 32),
            ("Password", "[64]byte", 64),
            ("Security", "<WifiSecurity>", 1),
        ]
        assert {v["name"]: v["value"] for v in enums["WifiInterface"]["values"]} == {
            "UNKNOWN": 0,
            "SOFT_AP": 1,
            "STATION": 2,
        }
        assert enums["WifiSecurity"]["values"][-1] == {
            "name": "WPA2_MIXED_PSK",
            "value": 7,
        }
        assert len(enums["WifiSecurity"]["values"]) == 8

    def test_injected_definitions_validate(self):
        """The injected spec passes the same validation as a downloaded one."""
        enums, packets_by_category = apply_wifi_access_point_quirk({}, {})

        assert validate_protocol_spec(self._spec(enums, packets_by_category)) == []

    def test_leaves_upstream_definitions_untouched_when_present(self):
        """Once LIFX ship the packet, the upstream definitions win unchanged."""
        upstream_interface = {"type": "uint8", "values": [{"name": "X", "value": 0}]}
        upstream_security = {"type": "uint8", "values": [{"name": "Y", "value": 0}]}
        upstream_packets = {"wifi": {"WifiSetAccessPoint": {"pkt_type": 305}}}

        enums, packets_by_category = apply_wifi_access_point_quirk(
            {"WifiInterface": upstream_interface, "WifiSecurity": upstream_security},
            upstream_packets,
        )

        assert enums["WifiInterface"] is upstream_interface
        assert enums["WifiSecurity"] is upstream_security
        assert packets_by_category["wifi"] is upstream_packets["wifi"]

    def test_does_not_mutate_its_inputs(self):
        """The quirk returns new mappings rather than editing the parsed spec."""
        enums: dict[str, object] = {}
        packets_by_category: dict[str, object] = {}

        out_enums, out_packets = apply_wifi_access_point_quirk(
            enums, packets_by_category
        )
        out_packets["wifi"]["WifiSetAccessPoint"]["fields"].clear()

        assert enums == {} and packets_by_category == {}
        again = apply_wifi_access_point_quirk({}, {})[1]
        assert len(again["wifi"]["WifiSetAccessPoint"]["fields"]) == 4

    def test_validator_rejects_a_97_byte_variant(self):
        """A packet whose fields sum to 97 bytes but declares 98 is rejected."""
        enums, packets_by_category = apply_wifi_access_point_quirk({}, {})
        packet = packets_by_category["wifi"]["WifiSetAccessPoint"]
        packet["fields"][1] = {"name": "Ssid", "type": "[31]byte", "size_bytes": 31}

        errors = validate_protocol_spec(self._spec(enums, packets_by_category))

        assert len(errors) == 1
        assert "WifiSetAccessPoint" in errors[0]
        assert "97" in errors[0] and "98" in errors[0]

    def test_validator_counts_bit_runs_in_whole_bytes(self):
        """Bit-sized fields count as their packed width in bytes."""
        packets_by_category = {
            "x": {
                "P": {
                    "pkt_type": 1,
                    "size_bytes": 2,
                    "fields": [
                        {"name": "A", "type": "uint8", "size_bits": 4},
                        {"type": "reserved", "size_bits": 4},
                        {"name": "B", "type": "uint8", "size_bytes": 1},
                    ],
                }
            }
        }

        assert validate_protocol_spec(self._spec({}, packets_by_category)) == []

    def test_validator_skips_packets_without_a_checkable_size(self):
        """No declared size, or a field with no size, is not a size error."""
        packets_by_category = {
            "x": {
                "NoSize": {"pkt_type": 1, "fields": []},
                "NoFields": {"pkt_type": 2, "size_bytes": 4},
                "Unsized": {
                    "pkt_type": 3,
                    "size_bytes": 4,
                    "fields": [{"name": "A", "type": "uint8"}],
                },
            }
        }

        assert validate_protocol_spec(self._spec({}, packets_by_category)) == []

    def test_main_applies_the_quirk(self):
        """main() hands the generator packet 305 and both enums."""
        seen = {}

        def fake_types(enums, *args, upstream):
            seen["enums"] = enums
            return "x = 1\n"

        def fake_packets(packets, *args, upstream):
            seen["packets"] = packets
            return "y = 1\n"

        with (
            patch("lifx.protocol.generator.download_protocol", return_value={}),
            patch("lifx.protocol.generator.fetch_upstream_commit", return_value=STAMP),
            patch("lifx.protocol.generator.generate_types_file", fake_types),
            patch("lifx.protocol.generator.generate_packets_file", fake_packets),
            patch("lifx.protocol.generator.format_generated_files"),
            patch("builtins.open", mock_open()),
        ):
            generator_main()

        assert seen["packets"]["wifi"]["WifiSetAccessPoint"]["pkt_type"] == 305
        assert {"WifiInterface", "WifiSecurity"} <= set(seen["enums"])


class TestSensitiveFields:
    """A field marked sensitive stays out of the generated dataclass repr."""

    @staticmethod
    def _packets(sensitive):
        secret = {"name": "Secret", "type": "[8]byte", "size_bytes": 8}
        if sensitive:
            secret["sensitive"] = True
        return {
            "device": {
                "DeviceSetThing": {
                    "pkt_type": 9000,
                    "fields": [secret, {"name": "Plain", "type": "uint8"}],
                }
            }
        }

    def test_sensitive_field_is_emitted_without_repr(self):
        code = generate_nested_packet_code(self._packets(True))
        assert "secret: bytes = field(repr=False)" in code
        assert "plain: int\n" in code

    def test_plain_field_is_emitted_unchanged(self):
        code = generate_nested_packet_code(self._packets(False))
        assert "secret: bytes\n" in code
        assert "repr=False" not in code

    def test_packets_file_imports_field_only_when_used(self):
        with_secret = generate_packets_file(self._packets(True), {})
        without = generate_packets_file(self._packets(False), {})
        assert "from dataclasses import dataclass, field\n" in with_secret
        assert "from dataclasses import dataclass\n" in without

    def test_wifi_quirk_marks_only_the_password(self):
        _, packets = apply_wifi_access_point_quirk({}, {})
        fields = packets["wifi"]["WifiSetAccessPoint"]["fields"]
        assert [f["name"] for f in fields if f.get("sensitive")] == ["Password"]
