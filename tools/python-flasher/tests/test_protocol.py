from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from evse_flasher.cli import build_parser, main as cli_main
from evse_flasher.intel_hex import FLASH_PAGES, parse_hex_lines
from evse_flasher.protocol import (
    BOOTLOADER_SLAVE_ID,
    EvseFlashError,
    EvseFlasher,
    FlashConfig,
    LAST_PAGE_FLAG,
    MAGIC_VALUE,
    REG_ENTER_BOOTLOADER,
    REG_FIRMWARE_VERSION,
    REG_MAGIC,
)
from evse_flasher.transport import ModbusTransportError, parse_tcp_endpoint, resolve_serial_port


def _sample_image():
    # Minimal valid Intel HEX image
    return parse_hex_lines([":0400000001020304F2", ":00000001FF"])


class FakeTransport:
    """In-memory mock ModbusTransport simulating EVSE app & bootloader behavior."""

    def __init__(
        self,
        app_slave_id: int | None = 1,
        app_version: int = 0x0210,
        bl_version: int = 0x0105,
        in_bootloader: bool = False,
        enter_bootloader_times_out: bool = False,
        fail_page_attempts: dict[int, int] | None = None,
        bootloader_responds: bool = True,
    ) -> None:
        self.description = "FakeTransport"
        self.app_slave_id = app_slave_id
        self.app_version = app_version
        self.bl_version = bl_version
        self.in_bootloader = in_bootloader
        self.magic_unlocked = False
        self.enter_bootloader_times_out = enter_bootloader_times_out
        self.fail_page_attempts = dict(fail_page_attempts or {})
        self.bootloader_responds = bootloader_responds

        self.connected = False
        self.reconnect_count = 0
        self.calls: list[tuple] = []
        self.written_pages: dict[int, tuple[int, list[int]]] = {}

    def connect(self) -> None:
        self.connected = True
        self.calls.append(("connect",))

    def disconnect(self) -> None:
        self.connected = False
        self.calls.append(("disconnect",))

    def reconnect(self) -> None:
        self.reconnect_count += 1
        self.disconnect()
        self.connect()

    def read_input_registers(self, slave_id: int, address: int, count: int) -> list[int]:
        self.calls.append(("FC04", slave_id, address, count))
        if not self.connected:
            raise ModbusTransportError("not connected")

        if self.in_bootloader:
            if slave_id == BOOTLOADER_SLAVE_ID and self.bootloader_responds and address == REG_FIRMWARE_VERSION:
                return [self.bl_version]
            raise ModbusTransportError("timeout")

        if slave_id == self.app_slave_id:
            if address == REG_FIRMWARE_VERSION:
                return [self.app_version]
            if address == REG_ENTER_BOOTLOADER:
                if not self.magic_unlocked:
                    raise ModbusTransportError("magic not unlocked")
                self.in_bootloader = True
                if self.enter_bootloader_times_out:
                    raise ModbusTransportError("timeout on reboot")
                return [0x0000]
        raise ModbusTransportError("timeout")

    def write_single_register(self, slave_id: int, address: int, value: int) -> None:
        self.calls.append(("FC06", slave_id, address, value))
        if not self.connected:
            raise ModbusTransportError("not connected")
        if not self.in_bootloader and slave_id == self.app_slave_id and address == REG_MAGIC:
            if value == MAGIC_VALUE:
                self.magic_unlocked = True
                return
        raise ModbusTransportError("timeout")

    def write_multiple_registers(self, slave_id: int, address: int, values: list[int]) -> None:
        self.calls.append(("FC16", slave_id, address, len(values)))
        if not self.connected:
            raise ModbusTransportError("not connected")
        if not self.in_bootloader or slave_id != BOOTLOADER_SLAVE_ID or not self.bootloader_responds:
            raise ModbusTransportError("timeout")

        page_idx = address & 0xFF
        remaining_fails = self.fail_page_attempts.get(page_idx, 0)
        if remaining_fails > 0:
            self.fail_page_attempts[page_idx] = remaining_fails - 1
            raise ModbusTransportError(f"transient error on page {page_idx}")

        self.written_pages[page_idx] = (address, list(values))


FAST_CONFIG = FlashConfig(
    connect_delay_s=0.0,
    scan_delay_s=0.0,
    magic_delay_s=0.0,
    bootloader_delay_s=0.0,
    pre_flash_delay_s=0.0,
    page_delay_s=0.0,
    page_retries=3,
)


class TestProtocol(unittest.TestCase):
    def test_normal_flash_on_slave_12(self) -> None:
        image = _sample_image()
        transport = FakeTransport(app_slave_id=12, enter_bootloader_times_out=True)
        flasher = EvseFlasher(transport, config=FAST_CONFIG, sleep_fn=lambda _: None)

        result = flasher.flash_image(image)

        self.assertEqual(result.app_slave_id, 12)
        self.assertEqual(result.app_firmware_version, 0x0210)
        self.assertEqual(result.bootloader_slave_id, BOOTLOADER_SLAVE_ID)
        self.assertEqual(result.bootloader_version, 0x0105)
        self.assertEqual(result.pages_flashed, FLASH_PAGES)
        self.assertEqual(result.crc, image.crc)
        self.assertFalse(transport.connected)

        # Verify scan probed 1, 10, 11, 12
        fc04_probes = [c[1] for c in transport.calls if c[0] == "FC04" and c[2] == REG_FIRMWARE_VERSION]
        self.assertEqual(fc04_probes, [1, 10, 11, 12, BOOTLOADER_SLAVE_ID])

        # Verify magic + enterBootloader
        self.assertIn(("FC06", 12, REG_MAGIC, MAGIC_VALUE), transport.calls)
        self.assertIn(("FC04", 12, REG_ENTER_BOOTLOADER, 1), transport.calls)

        # Verify all 224 pages written with exact addresses (0..222 and 223|0x100 = 0x01DF)
        self.assertEqual(len(transport.written_pages), FLASH_PAGES)
        for p in range(FLASH_PAGES - 1):
            addr, regs = transport.written_pages[p]
            self.assertEqual(addr, p)
            self.assertEqual(regs, image.page_registers(p))
        last_addr, last_regs = transport.written_pages[223]
        self.assertEqual(last_addr, 223 | LAST_PAGE_FLAG)
        self.assertEqual(last_addr, 0x01DF)
        self.assertEqual(last_regs, image.page_registers(223))

    def test_already_in_bootloader_mode(self) -> None:
        image = _sample_image()
        transport = FakeTransport(app_slave_id=None, in_bootloader=True)
        flasher = EvseFlasher(transport, config=FAST_CONFIG, sleep_fn=lambda _: None)

        result = flasher.flash_image(image)
        self.assertIsNone(result.app_slave_id)
        self.assertEqual(result.bootloader_version, 0x0105)
        self.assertEqual(len(transport.written_pages), FLASH_PAGES)

    def test_page_retry_succeeds_on_third_attempt(self) -> None:
        image = _sample_image()
        transport = FakeTransport(
            app_slave_id=1,
            fail_page_attempts={5: 2, 223: 1},
        )
        flasher = EvseFlasher(transport, config=FAST_CONFIG, sleep_fn=lambda _: None)

        result = flasher.flash_image(image)
        self.assertEqual(result.pages_flashed, FLASH_PAGES)
        self.assertEqual(transport.reconnect_count, 3)

    def test_page_retry_exhausted_raises(self) -> None:
        image = _sample_image()
        transport = FakeTransport(app_slave_id=1, fail_page_attempts={10: 3})
        flasher = EvseFlasher(transport, config=FAST_CONFIG, sleep_fn=lambda _: None)

        with self.assertRaisesRegex(EvseFlashError, "Failed to flash page 10"):
            flasher.flash_image(image)
        self.assertFalse(transport.connected)

    def test_no_device_responding_raises(self) -> None:
        image = _sample_image()
        transport = FakeTransport(app_slave_id=None, in_bootloader=False, bootloader_responds=False)
        flasher = EvseFlasher(transport, config=FAST_CONFIG, sleep_fn=lambda _: None)

        with self.assertRaisesRegex(EvseFlashError, "No device responding"):
            flasher.flash_image(image)
        self.assertFalse(transport.connected)


class TestCliAndHelpers(unittest.TestCase):
    def test_parse_tcp_endpoint(self) -> None:
        self.assertEqual(parse_tcp_endpoint("192.168.1.50"), ("192.168.1.50", 502))
        self.assertEqual(parse_tcp_endpoint("192.168.1.50:1502"), ("192.168.1.50", 1502))
        self.assertEqual(parse_tcp_endpoint("[::1]:5020"), ("::1", 5020))
        self.assertEqual(parse_tcp_endpoint("[::1]"), ("::1", 502))
        with self.assertRaises(ValueError):
            parse_tcp_endpoint("192.168.1.50:99999")

    def test_cli_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hex_path = Path(tmpdir) / "fw.hex"
            hex_path.write_text(":0400000001020304F2\n:00000001FF\n", encoding="ascii")
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("evse_flasher.cli._configure_logging"):
                rc = cli_main([str(hex_path), "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("HEX OK", buf.getvalue())
            self.assertIn("CRC-16/MODBUS", buf.getvalue())

    def test_cli_arg_parsing(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["fw.hex", "--tcp", "10.0.0.5:1502", "--rtu-over-tcp", "--slave-id", "12"])
        self.assertEqual(args.hex_file, "fw.hex")
        self.assertEqual(args.tcp, "10.0.0.5:1502")
        self.assertTrue(args.rtu_over_tcp)
        self.assertEqual(args.slave_id, 12)

    def test_resolve_serial_port_auto_detect(self) -> None:
        fake_ports = [
            mock.Mock(device="/dev/cu.Bluetooth-Incoming-Port"),
            mock.Mock(device="/dev/tty.usbserial-1410"),
            mock.Mock(device="/dev/tty.usbserial-1420"),
        ]
        with mock.patch("serial.tools.list_ports.comports", return_value=fake_ports):
            self.assertEqual(resolve_serial_port(None), "/dev/tty.usbserial-1410")
            self.assertEqual(resolve_serial_port("1420"), "/dev/tty.usbserial-1420")
            with self.assertRaises(ModbusTransportError):
                resolve_serial_port("nonexistent_pattern")


if __name__ == "__main__":
    unittest.main()
