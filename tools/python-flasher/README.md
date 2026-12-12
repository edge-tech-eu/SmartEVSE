# EVSE Modbus Flasher (Python)

A Python reimplementation of the Java EVSE Modbus flasher (`EdgeModBusFlasher.jar`), supporting external Intel `.hex` files and flashing over both **Modbus RTU (serial)** and **Modbus-TCP**. For updates through a network RS485 gateway, see also [Firmware update](../../docs/en/firmware-update.md).

## Requirements

- Python 3.9+
- `pymodbus >= 3.6.0`
- `pyserial >= 3.5`

Optionally install as a CLI command (`evse-flasher`):

```bash
pip install -e .
```

Or run directly without installing:

```bash
python3 -m evse_flasher --help
```

## Usage

### Validate a `.hex` file (dry run)

```bash
python3 -m evse_flasher firmware.hex --dry-run
```

### Flash over Modbus RTU (Serial)

Auto-detect a USB-serial dongle (`tty.usbserial-*` / `ttyUSB*`, `9600 8N1`):

```bash
python3 -m evse_flasher firmware.hex
```

Specify an explicit serial port or regex pattern:

```bash
python3 -m evse_flasher firmware.hex --serial /dev/tty.usbserial-1410
```

### Flash over Modbus-TCP

Standard Modbus-TCP (MBAP framing, default port `502`):

```bash
python3 -m evse_flasher firmware.hex --tcp 192.168.1.50
python3 -m evse_flasher firmware.hex --tcp 192.168.1.50:1502
```

Transparent serial-to-Ethernet bridge using RTU-over-TCP framing:

```bash
python3 -m evse_flasher firmware.hex --tcp 192.168.1.50:8899 --rtu-over-tcp
```

### Scan for an EVSE without flashing

```bash
python3 -m evse_flasher --scan --serial /dev/tty.usbserial-1410
python3 -m evse_flasher --scan --tcp 192.168.1.50
```

### Common Options

- `--slave-id N`: Use a specific application slave ID instead of auto-scanning `1` and `10..16`.
- `--bootloader-id N`: Override bootloader slave ID (default `240` / `0xF0`).
- `--skip-bootloader-entry`: Talk directly to the bootloader if the board is already in bootloader mode.
- `--timeout SECONDS`: Modbus response timeout (default `1.0`).
- `--retries N`: Attempts per page write (default `3`).
- `-v` / `--verbose`: Enable debug logging including `pymodbus` traces.

## Protocol Summary

1. **Image preparation:** Parses the Intel `.hex` file into `224` pages × `128` bytes (`28,672` bytes total, `0xFF`-padded), computes CRC-16/MODBUS (`poly=0xA001`, `init=0xFFFF`) over the first `28,670` bytes, and writes the CRC little-endian into page `223` bytes `126..127`.
2. **Discovery:** Probes slave IDs `1`, then `10..16` via FC04 (`read_input_registers`, addr `5`, count `1`).
3. **Bootloader entry:** Writes `0x1234` via FC06 to register `514`, waits `100 ms`, reads FC04 register `13` (tolerating reboot timeout), then waits `1000 ms`.
4. **Bootloader handshake:** Reads FC04 register `5` from bootloader slave `240` (`0xF0`), then waits `100 ms`.
5. **Flashing:** Writes pages `0..222` (64 big-endian registers per page) via FC16 to slave `240` at register address `page` (`10 ms` between pages, up to `3` attempts each), followed by page `223` at register address `223 | 0x0100 = 0x01DF` (`479`) to signal the final page.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

Three tests compare against the Java flasher. They need the released flasher 2.10.19 unpacked in this folder, as `flasher_2_10_19/EdgeModBusFlasher.jar` (from the [v2.10.19 release](https://github.com/edge-tech-eu/SmartEVSE/releases/tag/v2.10.19)).

## Tested

On our bench (December 2026), over a USB-RS485 adapter: a charge controller updated to 2.10.27 in 45 s (224 pages, no retries, image CRC 0x05EC, the same as the Java flasher). A user has flashed his wallbox with it over an EW11 network gateway.
