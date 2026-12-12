"""Command-line interface for the Python EVSE Modbus Flasher."""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Sequence

from .intel_hex import FLASH_BYTES_PER_PAGE, FLASH_PAGES, load_hex_file
from .protocol import (
    BOOTLOADER_SLAVE_ID,
    EvseFlashError,
    EvseFlasher,
    FlashConfig,
    format_version,
)
from .transport import (
    DEFAULT_BAUDRATE,
    DEFAULT_TCP_PORT,
    DEFAULT_TIMEOUT_S,
    ModbusTransport,
    ModbusTransportError,
    create_rtu_transport,
    create_tcp_transport,
    parse_tcp_endpoint,
)


def _validate_slave_id(value: str) -> int:
    try:
        sid = int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid slave ID: {value!r}") from exc
    if not (1 <= sid <= 247):
        raise argparse.ArgumentTypeError(f"Slave ID must be between 1 and 247 (got {sid})")
    return sid


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evse-flasher",
        description="Flash an EVSE board with an Intel .hex firmware file over Modbus RTU or Modbus-TCP.",
    )
    parser.add_argument(
        "hex_file",
        nargs="?",
        help="Path to the Intel HEX firmware file to flash (required unless --scan is used).",
    )

    transport_group = parser.add_mutually_exclusive_group()
    transport_group.add_argument(
        "--serial",
        metavar="PORT_OR_PATTERN",
        help=(
            "Serial port path (e.g. /dev/tty.usbserial-XXXX, /dev/ttyUSB0, COM3) or regex pattern. "
            "If neither --serial nor --tcp is specified, auto-detects (tty.usbserial-|ttyUSB)."
        ),
    )
    transport_group.add_argument(
        "--tcp",
        metavar="HOST[:PORT]",
        help=f"Connect via Modbus-TCP to HOST (default port {DEFAULT_TCP_PORT}).",
    )

    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Override TCP port when using --tcp (default: {DEFAULT_TCP_PORT}).",
    )
    parser.add_argument(
        "--rtu-over-tcp",
        action="store_true",
        help="Use Modbus RTU framing over a raw TCP socket instead of standard Modbus-TCP (MBAP).",
    )
    parser.add_argument(
        "--baudrate",
        type=int,
        default=DEFAULT_BAUDRATE,
        help=f"Serial baud rate for Modbus RTU (default: {DEFAULT_BAUDRATE}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Modbus response timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--slave-id",
        type=_validate_slave_id,
        default=None,
        help="Application Modbus slave ID (1..247). If omitted, auto-scans 1 and 10..16.",
    )
    parser.add_argument(
        "--bootloader-id",
        type=_validate_slave_id,
        default=BOOTLOADER_SLAVE_ID,
        help=f"Bootloader Modbus slave ID (default: {BOOTLOADER_SLAVE_ID} / 0xF0).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Max attempts per page write (default: 3).",
    )
    parser.add_argument(
        "--page-delay",
        type=float,
        default=0.01,
        help="Delay in seconds between page writes (default: 0.01).",
    )
    parser.add_argument(
        "--skip-bootloader-entry",
        action="store_true",
        help="Skip probing application firmware and magic unlock; talk directly to the bootloader.",
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help="Scan for an EVSE device (slave IDs 1, 10..16, and bootloader 240) and exit without flashing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and validate the .hex file, print image stats and CRC-16, and exit without connecting.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging (including pymodbus wire-level details).",
    )
    return parser


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s" if verbose else "%(message)s",
        force=True,
    )
    logging.getLogger("pymodbus").setLevel(logging.DEBUG if verbose else logging.WARNING)


def _build_transport(args: argparse.Namespace) -> ModbusTransport:
    if args.tcp:
        host, port = parse_tcp_endpoint(args.tcp, default_port=DEFAULT_TCP_PORT)
        if args.port is not None:
            if not (1 <= args.port <= 65535):
                raise ValueError(f"TCP port out of range (1..65535): {args.port}")
            port = args.port
        return create_tcp_transport(
            host=host,
            port=port,
            timeout=args.timeout,
            rtu_over_tcp=args.rtu_over_tcp,
        )
    return create_rtu_transport(
        port=args.serial,
        baudrate=args.baudrate,
        timeout=args.timeout,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.port is not None and not args.tcp:
        parser.error("--port can only be used together with --tcp")
    if args.rtu_over_tcp and not args.tcp:
        parser.error("--rtu-over-tcp can only be used together with --tcp")
    if args.retries < 1:
        parser.error("--retries must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")
    if args.page_delay < 0:
        parser.error("--page-delay must be >= 0")
    if not args.scan and not args.hex_file:
        parser.error("hex_file is required unless --scan is specified")

    _configure_logging(args.verbose)

    config = FlashConfig(
        bootloader_slave_id=args.bootloader_id,
        page_delay_s=args.page_delay,
        page_retries=args.retries,
    )

    if args.dry_run:
        if not args.hex_file:
            parser.error("hex_file is required with --dry-run")
        try:
            image = load_hex_file(args.hex_file)
        except (OSError, ValueError) as exc:
            print(f"Error loading HEX file: {exc}", file=sys.stderr)
            return 1
        print(
            f"HEX OK: {args.hex_file}\n"
            f"  Address range : 0x{image.min_addr:04X}..0x{image.max_addr:04X} ({image.data_bytes} data bytes)\n"
            f"  Flash geometry: {len(image.pages)} pages x {FLASH_BYTES_PER_PAGE} bytes "
            f"({FLASH_PAGES * FLASH_BYTES_PER_PAGE} bytes total)\n"
            f"  CRC-16/MODBUS : 0x{image.crc:04X} (trailer bytes: 0x{image.crc & 0xFF:02X}, 0x{(image.crc >> 8) & 0xFF:02X})"
        )
        return 0

    if args.scan:
        try:
            transport = _build_transport(args)
            print(f"Scanning via {transport.description}...")
            flasher = EvseFlasher(transport, config=config)
            if args.slave_id is not None:
                transport.connect()
                try:
                    ver = flasher.try_get_firmware_version(args.slave_id)
                finally:
                    transport.disconnect()
                found = (args.slave_id, ver) if ver is not None else None
            else:
                found = flasher.scan_device()
        except (ModbusTransportError, ValueError) as exc:
            print(f"Scan error: {exc}", file=sys.stderr)
            return 1

        if found is None:
            print("No EVSE device responded.", file=sys.stderr)
            return 1
        sid, ver = found
        mode = "bootloader" if sid == args.bootloader_id else "application"
        print(f"Found EVSE ({mode}) at slave {sid}: firmware version {format_version(ver)}")
        return 0

    try:
        image = load_hex_file(args.hex_file)
    except (OSError, ValueError) as exc:
        print(f"Error loading HEX file: {exc}", file=sys.stderr)
        return 1

    print(
        f"Loaded {args.hex_file}: 0x{image.min_addr:04X}..0x{image.max_addr:04X} "
        f"({image.data_bytes} bytes), CRC-16 = 0x{image.crc:04X}"
    )

    try:
        transport = _build_transport(args)
    except (ModbusTransportError, ValueError) as exc:
        print(f"Transport error: {exc}", file=sys.stderr)
        return 1

    print(f"Connecting via {transport.description}...")
    flasher = EvseFlasher(transport, config=config)

    def _on_progress(page_index: int, total_pages: int, is_last: bool) -> None:
        print(f"flashing page {page_index}/{total_pages - 1} (last page = {is_last})")

    try:
        result = flasher.flash_image(
            image,
            slave_id=args.slave_id,
            skip_bootloader_entry=args.skip_bootloader_entry,
            progress_cb=_on_progress,
        )
    except (EvseFlashError, ModbusTransportError) as exc:
        print(f"Flash failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Flash complete: {result.pages_flashed} pages written to bootloader slave "
        f"{result.bootloader_slave_id} (version {format_version(result.bootloader_version)}), "
        f"CRC-16 = 0x{result.crc:04X}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
