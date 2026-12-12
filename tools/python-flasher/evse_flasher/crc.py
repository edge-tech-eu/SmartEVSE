"""CRC-16/MODBUS implementation matching jlibmodbus.utils.CRC16 and EVSE bootloader."""

from __future__ import annotations

CRC16_INITIAL = 0xFFFF
CRC16_POLY = 0xA001


def _build_crc16_table() -> tuple[int, ...]:
    table = []
    for idx in range(256):
        crc = idx
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ CRC16_POLY
            else:
                crc >>= 1
        table.append(crc & 0xFFFF)
    return tuple(table)


_CRC16_TABLE: tuple[int, ...] = _build_crc16_table()


def update_crc16(crc: int, byte: int) -> int:
    """Update a running CRC-16/MODBUS value with a single byte."""
    crc &= 0xFFFF
    return ((crc >> 8) ^ _CRC16_TABLE[(crc ^ byte) & 0xFF]) & 0xFFFF


def crc16_modbus(data: bytes | bytearray | memoryview, initial: int = CRC16_INITIAL) -> int:
    """Compute CRC-16/MODBUS (poly 0xA001 reflected, init 0xFFFF, no final XOR)."""
    crc = initial & 0xFFFF
    table = _CRC16_TABLE
    for byte in data:
        crc = (crc >> 8) ^ table[(crc ^ byte) & 0xFF]
    return crc & 0xFFFF
