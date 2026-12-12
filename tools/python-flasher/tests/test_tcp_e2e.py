from __future__ import annotations

import io
from pathlib import Path
import socketserver
import struct
import threading
import unittest
from unittest import mock
import zipfile

from evse_flasher.cli import main as cli_main

from evse_flasher.crc import crc16_modbus
from evse_flasher.intel_hex import FLASH_BYTES_PER_PAGE, FLASH_PAGES, parse_hex_lines
from evse_flasher.protocol import (
    BOOTLOADER_SLAVE_ID,
    EvseFlasher,
    FlashConfig,
    LAST_PAGE_FLAG,
    MAGIC_VALUE,
    REG_ENTER_BOOTLOADER,
    REG_FIRMWARE_VERSION,
    REG_MAGIC,
)
from evse_flasher.transport import create_tcp_transport

JAR_PATH = Path(__file__).resolve().parent.parent / "flasher_2_10_19" / "EdgeModBusFlasher.jar"


class SimulatedEvseState:
    """Thread-safe EVSE application + bootloader state machine for loopback TCP tests."""

    def __init__(self, app_slave_id: int = 12, app_version: int = 0x0210, bl_version: int = 0x0109) -> None:
        self.lock = threading.Lock()
        self.app_slave_id = app_slave_id
        self.app_version = app_version
        self.bl_version = bl_version
        self.magic_unlocked = False
        self.in_bootloader = False
        self.pages: dict[int, bytes] = {}
        self.last_page_received = False

    def handle_pdu(self, unit_id: int, pdu: bytes) -> bytes | None:
        """Process a Modbus PDU and return a response PDU, or None to simulate silence/timeout."""
        with self.lock:
            fc = pdu[0]
            if not self.in_bootloader:
                if unit_id != self.app_slave_id:
                    return None
                if fc == 0x04:  # Read Input Registers
                    addr, count = struct.unpack(">HH", pdu[1:5])
                    if addr == REG_FIRMWARE_VERSION and count == 1:
                        return struct.pack(">BBH", 0x04, 2, self.app_version)
                    if addr == REG_ENTER_BOOTLOADER and count == 1 and self.magic_unlocked:
                        self.in_bootloader = True
                        return struct.pack(">BBH", 0x04, 2, 0x0000)
                    return struct.pack(">BB", fc | 0x80, 0x02)
                if fc == 0x06:  # Write Single Register
                    addr, value = struct.unpack(">HH", pdu[1:5])
                    if addr == REG_MAGIC and value == MAGIC_VALUE:
                        self.magic_unlocked = True
                        return pdu[:5]
                    return struct.pack(">BB", fc | 0x80, 0x02)
                return struct.pack(">BB", fc | 0x80, 0x01)

            # Bootloader mode (slave 240 / 0xF0)
            if unit_id != BOOTLOADER_SLAVE_ID:
                return None
            if fc == 0x04:
                addr, count = struct.unpack(">HH", pdu[1:5])
                if addr == REG_FIRMWARE_VERSION and count == 1:
                    return struct.pack(">BBH", 0x04, 2, self.bl_version)
                return struct.pack(">BB", fc | 0x80, 0x02)
            if fc == 0x10:  # Write Multiple Registers
                addr, qty, byte_count = struct.unpack(">HHB", pdu[1:6])
                payload = pdu[6 : 6 + byte_count]
                if qty != 64 or byte_count != 128 or len(payload) != 128:
                    return struct.pack(">BB", fc | 0x80, 0x03)
                is_last = bool(addr & LAST_PAGE_FLAG)
                page_idx = addr & 0xFF
                self.pages[page_idx] = payload
                if is_last and page_idx == FLASH_PAGES - 1:
                    self.last_page_received = True
                return struct.pack(">BHH", 0x10, addr, qty)
            return struct.pack(">BB", fc | 0x80, 0x01)


def _recv_exact(sock, n: int) -> bytes | None:
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class _ModbusTcpHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: SimulatedEvseState = self.server.evse_state  # type: ignore[attr-defined]
        rtu_over_tcp: bool = self.server.rtu_over_tcp  # type: ignore[attr-defined]
        self.request.settimeout(2.0)

        while True:
            try:
                if not rtu_over_tcp:
                    mbap = _recv_exact(self.request, 7)
                    if mbap is None:
                        return
                    tid, pid, length, unit_id = struct.unpack(">HHHB", mbap)
                    assert pid == 0
                    pdu = _recv_exact(self.request, length - 1)
                    if pdu is None:
                        return
                    resp_pdu = state.handle_pdu(unit_id, pdu)
                    if resp_pdu is not None:
                        resp_mbap = struct.pack(">HHHB", tid, 0, len(resp_pdu) + 1, unit_id)
                        self.request.sendall(resp_mbap + resp_pdu)
                else:
                    head = _recv_exact(self.request, 2)
                    if head is None:
                        return
                    unit_id, fc = head[0], head[1]
                    if fc in (0x04, 0x06):
                        rest = _recv_exact(self.request, 6)
                        if rest is None:
                            return
                        frame = head + rest
                    elif fc == 0x10:
                        hdr = _recv_exact(self.request, 5)
                        if hdr is None:
                            return
                        byte_count = hdr[4]
                        rest = _recv_exact(self.request, byte_count + 2)
                        if rest is None:
                            return
                        frame = head + hdr + rest
                    else:
                        return
                    # Verify incoming RTU CRC-16 (little-endian)
                    calc_crc = crc16_modbus(frame[:-2])
                    rx_crc = frame[-2] | (frame[-1] << 8)
                    assert calc_crc == rx_crc, f"RTU CRC mismatch: {calc_crc:04X} != {rx_crc:04X}"
                    resp_pdu = state.handle_pdu(unit_id, frame[1:-2])
                    if resp_pdu is not None:
                        body = bytes([unit_id]) + resp_pdu
                        crc = crc16_modbus(body)
                        self.request.sendall(body + struct.pack("<H", crc))
            except OSError:
                return


class _ReusableTcpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class TestModbusTcpEndToEnd(unittest.TestCase):
    def _run_e2e_flash(self, rtu_over_tcp: bool) -> None:
        with zipfile.ZipFile(JAR_PATH) as zf:
            lines = zf.read("data/main.hex").decode("ascii").splitlines()
        image = parse_hex_lines(lines)

        state = SimulatedEvseState(app_slave_id=12, app_version=0x0210, bl_version=0x0109)
        server = _ReusableTcpServer(("127.0.0.1", 0), _ModbusTcpHandler)
        server.evse_state = state  # type: ignore[attr-defined]
        server.rtu_over_tcp = rtu_over_tcp  # type: ignore[attr-defined]
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            transport = create_tcp_transport(
                host=host,
                port=port,
                timeout=0.15,
                rtu_over_tcp=rtu_over_tcp,
            )
            config = FlashConfig(
                connect_delay_s=0.0,
                scan_delay_s=0.0,
                magic_delay_s=0.0,
                bootloader_delay_s=0.0,
                pre_flash_delay_s=0.0,
                page_delay_s=0.0,
                page_retries=2,
            )
            flasher = EvseFlasher(transport, config=config, sleep_fn=lambda _: None)
            result = flasher.flash_image(image)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

        self.assertEqual(result.app_slave_id, 12)
        self.assertEqual(result.app_firmware_version, 0x0210)
        self.assertEqual(result.bootloader_slave_id, BOOTLOADER_SLAVE_ID)
        self.assertEqual(result.bootloader_version, 0x0109)
        self.assertEqual(result.pages_flashed, FLASH_PAGES)
        self.assertTrue(state.last_page_received)
        self.assertEqual(len(state.pages), FLASH_PAGES)

        # Reconstruct full 28,672-byte flash image received by simulated EVSE bootloader
        received = b"".join(state.pages[i] for i in range(FLASH_PAGES))
        self.assertEqual(len(received), FLASH_PAGES * FLASH_BYTES_PER_PAGE)
        self.assertEqual(received, image.to_bytes())

        # Bootloader-side CRC-16 check over first 28,670 bytes against little-endian trailer
        computed_crc = crc16_modbus(received[:-2])
        trailer_crc = received[-2] | (received[-1] << 8)
        self.assertEqual(computed_crc, trailer_crc)
        self.assertEqual(computed_crc, 0x0960)

    def test_modbus_tcp_mbap_end_to_end(self) -> None:
        self._run_e2e_flash(rtu_over_tcp=False)

    def test_rtu_over_tcp_end_to_end(self) -> None:
        self._run_e2e_flash(rtu_over_tcp=True)

    def test_cli_scan_over_modbus_tcp(self) -> None:
        state = SimulatedEvseState(app_slave_id=1, app_version=0x0210)
        server = _ReusableTcpServer(("127.0.0.1", 0), _ModbusTcpHandler)
        server.evse_state = state  # type: ignore[attr-defined]
        server.rtu_over_tcp = False  # type: ignore[attr-defined]
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("evse_flasher.cli._configure_logging"):
                rc = cli_main(["--scan", "--tcp", f"{host}:{port}", "--timeout", "0.2"])
            self.assertEqual(rc, 0)
            self.assertIn("Found EVSE (application) at slave 1: firmware version 0210", buf.getvalue())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
