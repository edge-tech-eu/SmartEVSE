"""Python EVSE Modbus Flasher (Serial RTU and Modbus-TCP)."""

from __future__ import annotations

from .crc import crc16_modbus, update_crc16
from .intel_hex import (
    FLASH_BYTES_PER_PAGE,
    FLASH_PAGES,
    FLASH_TOTAL_BYTES,
    FlashImage,
    load_hex_file,
    parse_hex_lines,
)
from .protocol import (
    BOOTLOADER_SLAVE_ID,
    DEFAULT_SCAN_SLAVE_IDS,
    EvseFlashError,
    EvseFlasher,
    FlashConfig,
    FlashResult,
    format_version,
)
from .transport import (
    ModbusTransport,
    ModbusTransportError,
    PymodbusTransport,
    create_rtu_transport,
    create_tcp_transport,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "BOOTLOADER_SLAVE_ID",
    "DEFAULT_SCAN_SLAVE_IDS",
    "EvseFlashError",
    "EvseFlasher",
    "FLASH_BYTES_PER_PAGE",
    "FLASH_PAGES",
    "FLASH_TOTAL_BYTES",
    "FlashConfig",
    "FlashImage",
    "FlashResult",
    "ModbusTransport",
    "ModbusTransportError",
    "PymodbusTransport",
    "crc16_modbus",
    "create_rtu_transport",
    "create_tcp_transport",
    "format_version",
    "load_hex_file",
    "parse_hex_lines",
    "update_crc16",
]
