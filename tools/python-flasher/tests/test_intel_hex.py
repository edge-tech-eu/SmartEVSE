from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
import zipfile

from evse_flasher.crc import crc16_modbus
from evse_flasher.intel_hex import (
    FLASH_BYTES_PER_PAGE,
    FLASH_PAGES,
    FLASH_TOTAL_BYTES,
    REGISTERS_PER_PAGE,
    load_hex_file,
    parse_hex_lines,
)

JAR_PATH = Path(__file__).resolve().parent.parent / "flasher_2_10_19" / "EdgeModBusFlasher.jar"


def _make_record(addr: int, rtype: int, data: bytes) -> str:
    raw = bytes([len(data), (addr >> 8) & 0xFF, addr & 0xFF, rtype]) + data
    checksum = (-sum(raw)) & 0xFF
    return ":" + (raw + bytes([checksum])).hex().upper()


class TestIntelHex(unittest.TestCase):
    def test_bundled_jar_main_hex_matches_java(self) -> None:
        self.assertTrue(JAR_PATH.is_file(), f"Reference JAR not found at {JAR_PATH}")
        with zipfile.ZipFile(JAR_PATH) as zf:
            lines = zf.read("data/main.hex").decode("ascii").splitlines()

        image = parse_hex_lines(lines)
        self.assertEqual(len(image.pages), FLASH_PAGES)
        self.assertTrue(all(len(p) == FLASH_BYTES_PER_PAGE for p in image.pages))
        self.assertEqual(image.min_addr, 0x0000)
        self.assertEqual(image.max_addr, 0x565F)
        self.assertEqual(image.crc, 0x0960)

        # Last two bytes of page 223 hold little-endian CRC-16
        self.assertEqual(image.pages[223][126], 0x60)
        self.assertEqual(image.pages[223][127], 0x09)

        # Unused space between 0x5660 and 0x6FFD is 0xFF-padded
        flat = image.to_bytes()
        self.assertEqual(len(flat), FLASH_TOTAL_BYTES)
        self.assertEqual(flat[0x5660:0x6FFE], b"\xFF" * (0x6FFE - 0x5660))
        self.assertEqual(crc16_modbus(flat[:-2]), image.crc)

        # Verify register packing on first and last page (matches EVSE.flashPageSingle)
        regs0 = image.page_registers(0)
        self.assertEqual(len(regs0), REGISTERS_PER_PAGE)
        self.assertEqual(regs0[0], 0x0C94)
        self.assertEqual(regs0[1], 0x0205)

        regs_last = image.page_registers(223)
        self.assertEqual(len(regs_last), REGISTERS_PER_PAGE)
        self.assertEqual(regs_last[63], 0x6009)  # page[126]=0x60 (hi), page[127]=0x09 (lo)

    def test_load_hex_file_from_disk(self) -> None:
        lines = [
            _make_record(0x0000, 0x00, b"\x01\x02\x03\x04"),
            _make_record(0x0000, 0x01, b""),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            hex_path = Path(tmpdir) / "test.hex"
            hex_path.write_text("\n".join(lines) + "\n", encoding="ascii")
            image = load_hex_file(hex_path)
        self.assertEqual(image.pages[0][:6], b"\x01\x02\x03\x04\xFF\xFF")
        self.assertEqual(image.data_bytes, 4)

    def test_extended_address_records(self) -> None:
        # Extended linear address 0x0000 -> base 0x0000, plus extended segment 0x0010 -> base 0x0100
        lines = [
            _make_record(0x0000, 0x04, b"\x00\x00"),
            _make_record(0x0000, 0x00, b"\xAA\xBB"),
            _make_record(0x0000, 0x02, b"\x00\x10"),
            _make_record(0x0004, 0x00, b"\xCC\xDD"),
            _make_record(0x0000, 0x01, b""),
        ]
        image = parse_hex_lines(lines)
        flat = image.to_bytes()
        self.assertEqual(flat[0x0000:0x0002], b"\xAA\xBB")
        self.assertEqual(flat[0x0104:0x0106], b"\xCC\xDD")

    def test_rejects_bad_checksum(self) -> None:
        bad_line = _make_record(0x0000, 0x00, b"\x11\x22")[:-2] + "00"
        with self.assertRaisesRegex(ValueError, "checksum"):
            parse_hex_lines([bad_line, _make_record(0x0000, 0x01, b"")])

    def test_rejects_oversized_address(self) -> None:
        lines = [
            _make_record(0x7000, 0x00, b"\x00"),
            _make_record(0x0000, 0x01, b""),
        ]
        with self.assertRaisesRegex(ValueError, "exceeds flash size"):
            parse_hex_lines(lines)

    def test_rejects_empty_hex(self) -> None:
        with self.assertRaisesRegex(ValueError, "no data records"):
            parse_hex_lines([_make_record(0x0000, 0x01, b"")])


if __name__ == "__main__":
    unittest.main()
