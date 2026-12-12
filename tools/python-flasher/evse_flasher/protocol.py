"""EVSE Modbus flashing protocol state machine matching EdgeModBusFlasher.jar."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import time
from typing import Callable, Iterable

from .intel_hex import FLASH_PAGES, FlashImage
from .transport import ModbusTransport, ModbusTransportError

logger = logging.getLogger(__name__)

# Register addresses (0-based, matching jlibmodbus / EVSE.class)
REG_SERIAL_START = 0
REG_SERIAL_COUNT = 5
REG_FIRMWARE_VERSION = 5
REG_RESTART = 12
REG_ENTER_BOOTLOADER = 13
REG_BOOTLOADER_VERSION = 1280
REG_MAGIC = 514

MAGIC_VALUE = 0x1234  # 4660
BOOTLOADER_SLAVE_ID = 240  # 0xF0
LAST_PAGE_FLAG = 0x0100  # 256 (OR'd into register start address on final page)

DEFAULT_SCAN_SLAVE_IDS: tuple[int, ...] = (1, 10, 11, 12, 13, 14, 15, 16)


class EvseFlashError(Exception):
    """Raised when the EVSE flashing procedure fails."""


@dataclass(frozen=True)
class FlashConfig:
    """Protocol IDs, delays, and retry counts matching EdgeModBusFlasher.class."""

    scan_slave_ids: tuple[int, ...] = DEFAULT_SCAN_SLAVE_IDS
    bootloader_slave_id: int = BOOTLOADER_SLAVE_ID
    connect_delay_s: float = 1.0
    scan_delay_s: float = 0.03
    magic_delay_s: float = 0.1
    bootloader_delay_s: float = 1.0
    pre_flash_delay_s: float = 0.1
    page_delay_s: float = 0.01
    page_retries: int = 3


@dataclass(frozen=True)
class FlashResult:
    """Summary returned after a successful flash operation."""

    app_slave_id: int | None
    app_firmware_version: int | None
    bootloader_slave_id: int
    bootloader_version: int
    pages_flashed: int
    crc: int


def format_version(raw: int) -> str:
    """Format a 16-bit EVSE firmware/bootloader register as 4-digit hex (matching EVSE.toHex)."""
    return f"{(raw >> 8) & 0xFF:02x}{raw & 0xFF:02x}"


class EvseFlasher:
    """Implements EVSE discovery, bootloader entry, and 224-page Modbus flashing."""

    def __init__(
        self,
        transport: ModbusTransport,
        config: FlashConfig | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self.config = config or FlashConfig()
        self._sleep = sleep_fn

    def _wait(self, seconds: float) -> None:
        if seconds > 0:
            self._sleep(seconds)

    def get_firmware_version(self, slave_id: int) -> int:
        """Read firmware version register (FC04 addr 5, count 1)."""
        regs = self.transport.read_input_registers(slave_id, REG_FIRMWARE_VERSION, 1)
        return regs[0] & 0xFFFF

    def try_get_firmware_version(self, slave_id: int) -> int | None:
        """Attempt to read firmware version, returning None on transport error."""
        try:
            return self.get_firmware_version(slave_id)
        except ModbusTransportError as exc:
            logger.debug("Slave %d did not respond to firmware query: %s", slave_id, exc)
            return None

    def scan_slave_id(
        self,
        slave_ids: Iterable[int] | None = None,
        include_bootloader: bool = False,
    ) -> tuple[int, int] | None:
        """Probe candidate slave IDs in order and return the first (slave_id, version) found."""
        ids = list(self.config.scan_slave_ids if slave_ids is None else slave_ids)
        if include_bootloader and self.config.bootloader_slave_id not in ids:
            ids.append(self.config.bootloader_slave_id)

        for idx, slave_id in enumerate(ids):
            if idx > 0:
                self._wait(self.config.scan_delay_s)
            version = self.try_get_firmware_version(slave_id)
            if version is not None:
                logger.info("[%d] Firmware version %s", slave_id, format_version(version))
                return slave_id, version
        return None

    def enter_bootloader(self, slave_id: int) -> None:
        """Send magic unlock (FC06 addr 514 = 0x1234) and enter bootloader (FC04 addr 13).

        Matches EdgeModBusFlasher.main + EVSE.enterBootloader:
        - If writing magic fails, assume the board may already be in bootloader mode and reconnect.
        - If reading register 13 times out (expected when MCU resets immediately), tolerate it.
        """
        try:
            logger.info("Sending bootloader magic (0x%04X) to slave %d...", MAGIC_VALUE, slave_id)
            self.transport.write_single_register(slave_id, REG_MAGIC, MAGIC_VALUE)
            self._wait(self.config.magic_delay_s)
            try:
                resp = self.transport.read_input_registers(slave_id, REG_ENTER_BOOTLOADER, 1)
                logger.info("enterBootloader answer: %s", format_version(resp[0]))
            except ModbusTransportError as exc:
                # EVSE.enterBootloader catches ModbusIOException and continues; MCU may reset immediately.
                logger.info("enterBootloader returned no reply (expected on reboot): %s", exc)
        except ModbusTransportError as exc:
            logger.warning("Failed to trigger bootloader on slave %d (%s); already in bootloader mode?", slave_id, exc)
            self.transport.reconnect()

    def flash_page(
        self,
        page_index: int,
        registers: list[int],
        last_page: bool = False,
    ) -> None:
        """Write a single 64-register page to the bootloader with retry support."""
        start_address = page_index | LAST_PAGE_FLAG if last_page else page_index
        attempts = max(1, self.config.page_retries)

        for attempt in range(1, attempts + 1):
            try:
                self.transport.write_multiple_registers(
                    self.config.bootloader_slave_id,
                    start_address,
                    registers,
                )
                return
            except ModbusTransportError as exc:
                if attempt < attempts:
                    logger.warning(
                        "Page %d write failed (attempt %d/%d): %s — retrying",
                        page_index,
                        attempt,
                        attempts,
                        exc,
                    )
                    try:
                        self.transport.reconnect()
                    except ModbusTransportError as reconnect_exc:
                        logger.debug("Reconnect before retry failed: %s", reconnect_exc)
                else:
                    raise EvseFlashError(
                        f"Failed to flash page {page_index} after {attempts} attempt(s): {exc}"
                    ) from exc

    def flash_pages(
        self,
        image: FlashImage,
        progress_cb: Callable[[int, int, bool], None] | None = None,
    ) -> None:
        """Flash all pages in ``image`` sequentially to the bootloader."""
        total = len(image.pages)
        if total != FLASH_PAGES:
            logger.warning("Flashing non-standard page count: %d (expected %d)", total, FLASH_PAGES)

        logger.info("Image CRC-16 = 0x%04x", image.crc)
        for page_index in range(total):
            is_last = page_index == total - 1
            if progress_cb is not None:
                progress_cb(page_index, total, is_last)
            else:
                logger.info("flashing page %d (last page = %s)", page_index, is_last)

            registers = image.page_registers(page_index)
            self.flash_page(page_index, registers, last_page=is_last)

            if not is_last:
                self._wait(self.config.page_delay_s)

    def flash_image(
        self,
        image: FlashImage,
        slave_id: int | None = None,
        skip_bootloader_entry: bool = False,
        progress_cb: Callable[[int, int, bool], None] | None = None,
    ) -> FlashResult:
        """Execute the full EVSE Modbus flashing workflow."""
        self.transport.connect()
        try:
            self._wait(self.config.connect_delay_s)

            app_slave_id: int | None = None
            app_fw_version: int | None = None

            if not skip_bootloader_entry:
                if slave_id is not None:
                    app_slave_id = slave_id
                    app_fw_version = self.try_get_firmware_version(slave_id)
                    if app_fw_version is not None:
                        logger.info("[%d] Firmware version %s", slave_id, format_version(app_fw_version))
                    self.enter_bootloader(slave_id)
                else:
                    found = self.scan_slave_id()
                    if found is not None:
                        app_slave_id, app_fw_version = found
                        self.enter_bootloader(app_slave_id)
                    else:
                        logger.info(
                            "No application firmware responded on slave IDs %s; checking bootloader (slave %d)...",
                            list(self.config.scan_slave_ids),
                            self.config.bootloader_slave_id,
                        )

                self._wait(self.config.bootloader_delay_s)

            try:
                bl_version = self.get_firmware_version(self.config.bootloader_slave_id)
            except ModbusTransportError as exc:
                raise EvseFlashError(
                    f"No device responding in bootloader mode (slave {self.config.bootloader_slave_id}): {exc}"
                ) from exc

            logger.info(
                "[%d] Bootloader firmware version %s",
                self.config.bootloader_slave_id,
                format_version(bl_version),
            )
            self._wait(self.config.pre_flash_delay_s)

            self.flash_pages(image, progress_cb=progress_cb)

            return FlashResult(
                app_slave_id=app_slave_id,
                app_firmware_version=app_fw_version,
                bootloader_slave_id=self.config.bootloader_slave_id,
                bootloader_version=bl_version,
                pages_flashed=len(image.pages),
                crc=image.crc,
            )
        finally:
            self.transport.disconnect()

    def scan_device(self) -> tuple[int, int] | None:
        """Connect and scan application IDs (1, 10..16) plus bootloader (240)."""
        self.transport.connect()
        try:
            self._wait(self.config.scan_delay_s)
            return self.scan_slave_id(include_bootloader=True)
        finally:
            self.transport.disconnect()
