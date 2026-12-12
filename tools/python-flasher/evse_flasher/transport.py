"""Modbus transport abstraction supporting Serial RTU, Modbus-TCP, and RTU-over-TCP."""

from __future__ import annotations

import inspect
import logging
import os
import re
from typing import Any, Protocol

from pymodbus.client import ModbusSerialClient, ModbusTcpClient
from pymodbus.exceptions import ModbusException
import serial.tools.list_ports

try:
    from pymodbus import FramerType as _FramerEnum
except ImportError:  # pymodbus 3.6.x
    from pymodbus import Framer as _FramerEnum  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_SERIAL_PATTERN = r"(tty\.usbserial-|ttyUSB)"
DEFAULT_BAUDRATE = 9600
DEFAULT_TCP_PORT = 502
DEFAULT_TIMEOUT_S = 1.0


class ModbusTransportError(Exception):
    """Raised when a Modbus I/O, connection, timeout, or protocol error occurs."""


class ModbusTransport(Protocol):
    """Minimal synchronous Modbus transport interface required by EvseFlasher."""

    description: str

    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def reconnect(self) -> None: ...
    def read_input_registers(self, slave_id: int, address: int, count: int) -> list[int]: ...
    def write_single_register(self, slave_id: int, address: int, value: int) -> None: ...
    def write_multiple_registers(self, slave_id: int, address: int, values: list[int]) -> None: ...


def _detect_slave_kwarg(client: Any) -> str:
    """Return 'device_id' for pymodbus >=3.10 or 'slave' for pymodbus 3.6-3.9."""
    params = inspect.signature(client.read_input_registers).parameters
    if "device_id" in params:
        return "device_id"
    return "slave"


class PymodbusTransport:
    """Thin synchronous wrapper over a pymodbus RTU or TCP client."""

    def __init__(self, client: Any, description: str) -> None:
        self._client = client
        self.description = description
        self._slave_kw = _detect_slave_kwarg(client)

    def connect(self) -> None:
        try:
            ok = self._client.connect()
        except (ModbusException, OSError) as exc:
            raise ModbusTransportError(f"Failed to connect to {self.description}: {exc}") from exc
        if not ok:
            raise ModbusTransportError(f"Failed to connect to {self.description}")

    def disconnect(self) -> None:
        try:
            self._client.close()
        except Exception as exc:  # pragma: no cover - defensive cleanup
            logger.debug("Error closing %s: %s", self.description, exc)

    def reconnect(self) -> None:
        self.disconnect()
        self.connect()

    def _check_response(self, response: Any, operation: str) -> Any:
        if response is None:
            raise ModbusTransportError(f"{operation}: empty response")
        if hasattr(response, "isError") and response.isError():
            raise ModbusTransportError(f"{operation}: {response}")
        return response

    def read_input_registers(self, slave_id: int, address: int, count: int) -> list[int]:
        op = f"FC04 read_input_registers(slave={slave_id}, addr=0x{address:04X}, count={count})"
        try:
            resp = self._client.read_input_registers(
                address=address,
                count=count,
                **{self._slave_kw: slave_id},
            )
        except (ModbusException, OSError) as exc:
            raise ModbusTransportError(f"{op}: {exc}") from exc
        resp = self._check_response(resp, op)
        registers = list(getattr(resp, "registers", []))
        if len(registers) != count:
            raise ModbusTransportError(f"{op}: expected {count} register(s), got {len(registers)}")
        return registers

    def write_single_register(self, slave_id: int, address: int, value: int) -> None:
        op = f"FC06 write_single_register(slave={slave_id}, addr=0x{address:04X}, value=0x{value:04X})"
        try:
            resp = self._client.write_register(
                address=address,
                value=value,
                **{self._slave_kw: slave_id},
            )
        except (ModbusException, OSError) as exc:
            raise ModbusTransportError(f"{op}: {exc}") from exc
        self._check_response(resp, op)

    def write_multiple_registers(self, slave_id: int, address: int, values: list[int]) -> None:
        op = (
            f"FC16 write_multiple_registers(slave={slave_id}, "
            f"addr=0x{address:04X}, count={len(values)})"
        )
        try:
            resp = self._client.write_registers(
                address=address,
                values=values,
                **{self._slave_kw: slave_id},
            )
        except (ModbusException, OSError) as exc:
            raise ModbusTransportError(f"{op}: {exc}") from exc
        self._check_response(resp, op)


def resolve_serial_port(port_or_pattern: str | None = None) -> str:
    """Resolve an explicit serial port path or auto-detect a matching USB dongle.

    Matches EdgeModBusFlasher.getModbusMaster behavior:
    - If an existing device path (or Windows COM port) is supplied, use it directly.
    - Otherwise enumerate available serial ports and select the first whose device
      name matches ``.*<pattern>.*`` (default: ``(tty\\.usbserial-|ttyUSB)``).
    """
    if port_or_pattern:
        if os.path.exists(port_or_pattern) or re.fullmatch(r"COM\d+", port_or_pattern, re.IGNORECASE):
            logger.info("Using serial device: %s", port_or_pattern)
            return port_or_pattern
        pattern = port_or_pattern
    else:
        pattern = DEFAULT_SERIAL_PATTERN

    ports = [p.device for p in serial.tools.list_ports.comports()]
    logger.info("Finding serial port matching (.*%s.*):", pattern)
    regex = re.compile(f".*{pattern}.*")

    matches: list[str] = []
    for idx, dev in enumerate(ports):
        logger.info("> %d: %s", idx, dev)
        if regex.fullmatch(dev):
            matches.append(dev)

    if not matches:
        available = ", ".join(ports) if ports else "(none)"
        raise ModbusTransportError(
            f"No serial port matched '{pattern}'. Available ports: {available}"
        )

    if len(matches) > 1:
        logger.warning(
            "More than one matching serial device detected (%s); using the first: %s",
            ", ".join(matches),
            matches[0],
        )

    logger.info("Using serial device: %s", matches[0])
    return matches[0]


def create_rtu_transport(
    port: str | None = None,
    baudrate: int = DEFAULT_BAUDRATE,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> PymodbusTransport:
    """Create a Modbus RTU transport over serial (default 9600 8N1)."""
    device = resolve_serial_port(port)
    client = ModbusSerialClient(
        port=device,
        framer=_FramerEnum.RTU,
        baudrate=baudrate,
        bytesize=8,
        parity="N",
        stopbits=1,
        timeout=timeout,
        retries=0,
    )
    return PymodbusTransport(client, description=f"RTU({device}@{baudrate} 8N1)")


def parse_tcp_endpoint(target: str, default_port: int = DEFAULT_TCP_PORT) -> tuple[str, int]:
    """Parse ``HOST`` or ``HOST:PORT`` (including bracketed IPv6 ``[::1]:502``)."""
    target = target.strip()
    if not target:
        raise ValueError("TCP host must not be empty")

    if target.startswith("["):
        match = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", target)
        if not match:
            raise ValueError(f"Invalid IPv6 TCP target: {target!r}")
        host = match.group(1)
        port = int(match.group(2)) if match.group(2) else default_port
    elif target.count(":") == 1:
        host, port_str = target.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError as exc:
            raise ValueError(f"Invalid TCP port in {target!r}") from exc
    else:
        host = target
        port = default_port

    if not host:
        raise ValueError(f"Missing TCP host in {target!r}")
    if not (1 <= port <= 65535):
        raise ValueError(f"TCP port out of range (1..65535): {port}")
    return host, port


def create_tcp_transport(
    host: str,
    port: int = DEFAULT_TCP_PORT,
    timeout: float = DEFAULT_TIMEOUT_S,
    rtu_over_tcp: bool = False,
) -> PymodbusTransport:
    """Create a Modbus-TCP (MBAP) or RTU-over-TCP transport."""
    framer = _FramerEnum.RTU if rtu_over_tcp else _FramerEnum.SOCKET
    client = ModbusTcpClient(
        host=host,
        port=port,
        framer=framer,
        timeout=timeout,
        retries=0,
    )
    mode = "RTU-over-TCP" if rtu_over_tcp else "Modbus-TCP"
    return PymodbusTransport(client, description=f"{mode}({host}:{port})")
