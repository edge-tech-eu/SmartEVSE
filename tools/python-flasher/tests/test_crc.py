from __future__ import annotations

import unittest

from evse_flasher.crc import CRC16_INITIAL, crc16_modbus, update_crc16


class TestCrc16Modbus(unittest.TestCase):
    def test_standard_check_vector(self) -> None:
        # Matches EVSE.main("123456789") -> standard CRC-16/MODBUS 0x4B37
        self.assertEqual(crc16_modbus(b"123456789"), 0x4B37)

    def test_byte_by_byte_matches_bulk(self) -> None:
        payload = bytes(range(256))
        crc = CRC16_INITIAL
        for b in payload:
            crc = update_crc16(crc, b)
        self.assertEqual(crc, crc16_modbus(payload))

    def test_matches_jlibmodbus_bitwise_reference(self) -> None:
        # Matches edgemodbusflasher.CRC.update_crc16 bitwise algorithm directly
        def java_update_crc16(crc: int, value: int) -> int:
            crc = (crc ^ value) & 0xFFFF
            for _ in range(8):
                if crc & 1:
                    crc = ((crc >> 1) ^ 40961) & 0xFFFF
                else:
                    crc = (crc >> 1) & 0xFFFF
            return crc

        sample = b"\x0C\x94\x02\x05\xFF\x00\xAB\xCD\x12\x34"
        crc = 0xFFFF
        for b in sample:
            crc = java_update_crc16(crc, b)
        self.assertEqual(crc, crc16_modbus(sample))


if __name__ == "__main__":
    unittest.main()
