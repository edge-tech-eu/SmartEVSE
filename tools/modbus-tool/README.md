# Modbus tool

`smartevse_tool.py` (the EdgeTech charge controller tool) is a small Python program to read and change the registers of the charge controller (EVSE-C-3x32A) from a PC. It shows all status and configuration registers in one table, and has menus to change settings and run actions.

## What it does

Each time it shows the screen, it:

1. reads the **input registers** (function 0x04) and decodes them: serial number, firmware version, time since boot, cable lock, pilot min/max, cable and advertised current, state and error, temperature, current and voltage per phase, energy (session, total and per phase), options, earth quality, UBRR, the PLC session block (0x0120–0x0129) and the bootloader version;
2. reads the **holding registers** (function 0x03) and decodes them: Modbus address, remote max current, magic/unlock code, challenge, settings bits, LED type, condition, UBRR, CP disconnect timing and type, and the time registers (0x0220–0x0221).

Registers that a firmware version does not have show as an error in the table; the rest still works. The PLC and time registers exist from firmware 2.10.25 / 2.10.26 on.

The action registers 0x000A to 0x0017 (save, factory defaults, reset, bootloader, and so on) are **not** read in the overview, because on the charge controller a read of these registers triggers the action. They are in the actions menu instead.

Then it shows a menu:

| Key | Action |
|---|---|
| 1 | Edit the settings bits (0x0204) interactively, then write to RAM or write and save |
| 2 | Edit the configuration registers 0x0200–0x020A and the time (0x0220–0x0221), or any holding register |
| 3 | Save to EEPROM (writes the magic code to 0x0202, then reads 0x000A) |
| 4 | Restart the charger (magic code, then reads 0x000C) |
| 5 | CP disconnect, to wake a car (reads 0x0017) |
| 6 | All system and lock actions: factory defaults, quiet reset, lock/unlock, I²C error count, and more. Dangerous actions ask for confirmation |
| r | Reload the screen |
| q | Quit |

Protected actions first write the magic code (default 0x1234) to 0x0202.

## Install

Python 3 and pymodbus 3.x:

```sh
pip install pymodbus
```

For a serial connection pymodbus also needs pyserial (`pip install pyserial`, or `pip install "pymodbus[serial]"`).

The code does not pin a pymodbus version. It works with versions that use `slave=` and with `device_id=` (3.10 and newer): it checks which keyword the installed version accepts at start-up and shows it in the header.

## Usage

```sh
python3 smartevse_tool.py <IP address or serial port> [Modbus address] [baud rate]
```

Run the tool without arguments to see the usage text.

- The **Modbus address** defaults to 1 (1–247, hex allowed, for example `0xF0` for the bootloader).
- The **baud rate** applies to serial and defaults to 9600 (19200 on a bus driven by an EVSE-SC-02).

The tool decides by the argument: a value that starts with `/dev/`, `COM` or `tty` is a serial port (Modbus RTU); anything else is an IP address (Modbus TCP).

**Serial (Modbus RTU)** with a USB-to-RS485 adapter wired to GND, A and B of the charge controller (3 × 0.75 mm² stranded multi-core, short branches):

```sh
python3 smartevse_tool.py /dev/ttyUSB0          # Linux
python3 smartevse_tool.py COM3 2 19200          # Windows, address 2, 19200 baud
```

Settings: 8N1, timeout 1 s.

**TCP (Modbus TCP)** through a Modbus TCP-to-RTU gateway on the RS485 bus:

```sh
python3 smartevse_tool.py 192.168.1.50
```

Settings: port 502, timeout 2 s.

Modbus TCP through a TCP-to-RTU gateway works for testing from a PC, but its response is slower. EdgeTech site controllers need tight responses from the charger, so they must be on a wired RS485 bus, not over Ethernet.

**Address 1.** The charger leaves the factory at address 1. Address 1 is special: after boot the charger does not answer there, only after a state change (press the button on the board, or plug in a car). EdgeTech site controllers move each new charger to its own address so all chargers can be reached. For your own controller, give the charger an address of 2 or higher via register 0x0200 (and save it). When reads fail at address 1, the tool prints this hint.

Do not connect the tool to a bus while a site controller or other master is running: a Modbus bus has one master.

## Registers

Decoding follows the [Modbus register map](../../docs/en/modbus-registers.md): currents, voltages and energy are in 1/256 units (divided by 256), the state is 1-indexed (1 = A, 2 = B, 3 = C, 4 = D), and the error byte is a bitmask (several errors can show at once).
