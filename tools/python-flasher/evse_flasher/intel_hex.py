"""Intel HEX parser and 224x128-byte EVSE flash image builder."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Iterable

from .crc import crc16_modbus

logger = logging.getLogger(__name__)

FLASH_PAGES = 224
FLASH_BYTES_PER_PAGE = 128
FLASH_TOTAL_BYTES = FLASH_PAGES * FLASH_BYTES_PER_PAGE  # 28,672 bytes (0x7000)
FLASH_CRC_OFFSET = FLASH_TOTAL_BYTES - 2  # 28,670 (page 223, bytes 126..127)
REGISTERS_PER_PAGE = FLASH_BYTES_PER_PAGE // 2  # 64 16-bit Modbus registers


@dataclass(frozen=True)
class FlashImage:
    """Prepared EVSE flash image (224 pages of 128 bytes with little-endian CRC-16 trailer)."""

    pages: tuple[bytes, ...]
    crc: int
    min_addr: int
    max_addr: int
    data_bytes: int

    def page_registers(self, page_index: int) -> list[int]:
        """Pack a 128-byte page into 64 big-endian 16-bit Modbus registers.

        Matches EVSE.flashPageSingle: reg[i] = 256 * page[2*i] + page[2*i + 1].
        """
        page = self.pages[page_index]
        return [
            (page[i] << 8) | page[i + 1]
            for i in range(0, len(page), 2)
        ]

    def to_bytes(self) -> bytes:
        """Return the full flat 28,672-byte flash image."""
        return b"".join(self.pages)


def _parse_hex_bytes(hex_str: str, line_no: int) -> bytes:
    if len(hex_str) % 2 != 0:
        raise ValueError(f"Line {line_no}: odd number of hex digits")
    try:
        return bytes.fromhex(hex_str)
    except ValueError as exc:
        raise ValueError(f"Line {line_no}: invalid hex data") from exc


def parse_hex_lines(
    lines: Iterable[str],
    num_pages: int = FLASH_PAGES,
    bytes_per_page: int = FLASH_BYTES_PER_PAGE,
    append_crc: bool = True,
) -> FlashImage:
    """Parse Intel HEX lines into an 0xFF-padded EVSE FlashImage.

    Supports record types:
    - 00: Data
    - 01: End Of File
    - 02: Extended Segment Address
    - 03: Start Segment Address (ignored)
    - 04: Extended Linear Address
    - 05: Start Linear Address (ignored)
    """
    if bytes_per_page % 2 != 0 or bytes_per_page <= 0:
        raise ValueError("bytes_per_page must be a positive even integer")
    if num_pages <= 0:
        raise ValueError("num_pages must be positive")

    total_bytes = num_pages * bytes_per_page
    crc_offset = total_bytes - 2
    buf = bytearray([0xFF] * total_bytes)

    base_address = 0
    min_addr: int | None = None
    max_addr: int | None = None
    data_bytes = 0
    eof_seen = False
    overwrote_crc_area = False

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"Line {line_no}: Intel HEX record must start with ':'")

        record = _parse_hex_bytes(line[1:], line_no)
        if len(record) < 5:
            raise ValueError(f"Line {line_no}: record too short ({len(record)} bytes)")

        byte_count = record[0]
        expected_len = 5 + byte_count
        if len(record) != expected_len:
            raise ValueError(
                f"Line {line_no}: length mismatch (expected {expected_len} bytes, got {len(record)})"
            )

        if (sum(record) & 0xFF) != 0:
            raise ValueError(f"Line {line_no}: Intel HEX checksum mismatch")

        addr = (record[1] << 8) | record[2]
        record_type = record[3]
        payload = record[4 : 4 + byte_count]

        if record_type == 0x00:
            for i, value in enumerate(payload):
                abs_addr = base_address + addr + i
                if abs_addr >= total_bytes:
                    raise ValueError(
                        f"Line {line_no}: address 0x{abs_addr:04X} exceeds flash size "
                        f"(0x{total_bytes:04X} = {num_pages} x {bytes_per_page} bytes)"
                    )
                if append_crc and abs_addr >= crc_offset:
                    overwrote_crc_area = True
                buf[abs_addr] = value
                if min_addr is None or abs_addr < min_addr:
                    min_addr = abs_addr
                if max_addr is None or abs_addr > max_addr:
                    max_addr = abs_addr
                data_bytes += 1
        elif record_type == 0x01:
            eof_seen = True
            break
        elif record_type == 0x02:
            if byte_count != 2:
                raise ValueError(f"Line {line_no}: invalid Extended Segment Address length")
            base_address = ((payload[0] << 8) | payload[1]) << 4
        elif record_type == 0x04:
            if byte_count != 2:
                raise ValueError(f"Line {line_no}: invalid Extended Linear Address length")
            base_address = ((payload[0] << 8) | payload[1]) << 16
        elif record_type in (0x03, 0x05):
            # Start segment / linear address metadata; not part of flash payload.
            continue
        else:
            raise ValueError(f"Line {line_no}: unsupported Intel HEX record type 0x{record_type:02X}")

    if data_bytes == 0:
        raise ValueError("Intel HEX file contains no data records")
    if not eof_seen:
        logger.warning("Intel HEX file did not contain an EOF (:00000001FF) record")
    if overwrote_crc_area:
        logger.warning(
            "HEX data touches CRC trailer bytes (0x%04X..0x%04X); overwriting with calculated CRC-16",
            crc_offset,
            total_bytes - 1,
        )

    crc = crc16_modbus(memoryview(buf)[:crc_offset])
    if append_crc:
        # Matches EVSE.addCrcToLastTwoBytes: little-endian CRC at page[223][126..127]
        buf[crc_offset] = crc & 0xFF
        buf[crc_offset + 1] = (crc >> 8) & 0xFF

    pages = tuple(
        bytes(buf[p * bytes_per_page : (p + 1) * bytes_per_page])
        for p in range(num_pages)
    )
    assert min_addr is not None and max_addr is not None
    return FlashImage(
        pages=pages,
        crc=crc,
        min_addr=min_addr,
        max_addr=max_addr,
        data_bytes=data_bytes,
    )


def load_hex_file(
    path: str | Path,
    num_pages: int = FLASH_PAGES,
    bytes_per_page: int = FLASH_BYTES_PER_PAGE,
    append_crc: bool = True,
) -> FlashImage:
    """Read and parse an Intel HEX file from disk."""
    hex_path = Path(path)
    if not hex_path.is_file():
        raise FileNotFoundError(f"HEX file not found: {hex_path}")
    with hex_path.open("r", encoding="ascii") as fh:
        return parse_hex_lines(
            fh,
            num_pages=num_pages,
            bytes_per_page=bytes_per_page,
            append_crc=append_crc,
        )
