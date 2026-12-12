English · [Nederlands](../nl/firmware-update.md)

# Firmware update

The charge controller's firmware is updated over Modbus, through the same RS485 bus you use to control it. You do not need to open the board or use a programmer. The flasher is attached to the [releases](https://github.com/edge-tech-eu/SmartEVSE/releases) of this repository as `EdgeModBusFlasher.jar`. The firmware it installs is inside the jar as `data/main.hex`.

## What you need

- Java (version 11 or later) on a PC: Windows, macOS or Linux.
- A USB-to-RS485 adapter on the charger's Modbus bus, wired to GND, A and B. Or a network RS485 gateway, see [below](#over-a-network-rs485-gateway).
- No other Modbus master active during the update. Stop evcc, Home Assistant or your own controller first, because a Modbus bus has one master.

## Flashing

```sh
java -jar EdgeModBusFlasher.jar            # macOS / Linux: uses the first tty.usbserial-* / ttyUSB* port
java -jar EdgeModBusFlasher.jar COM5       # Windows, or to choose a port: the argument is matched against the port names
```

The flasher:

1. finds the charger and reads its firmware version;
2. switches it to its **bootloader**, which always answers on address **240** (0xF0) at **9600 baud**;
3. writes the firmware in 224 pages of 128 bytes (about 40 s) and checks it;
4. starts the new firmware.

Afterwards, register `0x0005` shows the new version. The Modbus address and the settings (`0x0204`) are kept.

The flasher works at 9600 baud. Chargers on the bus of an EdgeTech site controller (EVSE-SC-02, 19200 baud) get their updates from the site controller.

**Another firmware version.** To install a different `.hex`, replace `data/main.hex` inside the jar (a jar is a zip file): rename your file to `main.hex` and put it in the jar's `data/` folder, for example with `zip EdgeModBusFlasher.jar data/main.hex`.

**If an update is interrupted** (power, cable, network), the charger stays in its bootloader: it does not charge, and it answers only on address 240. Run the flasher again. It finds no application, takes the "already in bootloader mode?" path and finishes the update. On our bench we stopped an update halfway, and the second run completed normally.

## Python flasher

[tools/python-flasher](../../tools/python-flasher/) does the same in Python (pymodbus), takes any `.hex` file directly, and can also connect over TCP: to a Modbus TCP gateway, or with `--rtu-over-tcp` to a gateway in transparent mode, without a virtual COM port.

```sh
python3 -m evse_flasher firmware.hex --serial COM5
python3 -m evse_flasher firmware.hex --tcp 192.168.1.50:8899 --rtu-over-tcp
```

## Over a network RS485 gateway

You can also update a charger that is reachable only through an RS485-to-Ethernet gateway (for example an Elfin EW11), without opening the charge point. We tested this on our bench, and a user has updated his wallbox this way over an EW11.

- Set the gateway to **transparent mode** (raw TCP server, also called "transparent transmission"), **not** to Modbus TCP gateway mode. Set the serial side to **9600 8N1**.
- Create a virtual COM port on the PC that connects to the gateway: on Windows, for example, the maker's tool (USR-VCOM for the EW11). Start the flasher with that port's name: `java -jar EdgeModBusFlasher.jar COM7`.
- Stop all other software that talks to the gateway. Many gateways accept only one TCP client.

Bench results (the flasher's own code, over a TCP-to-RS485 bridge):

| Network delay added | Time for a full update | Result |
|---|---|---|
| none | 39 s | OK |
| 50 ms each way | 76 s | OK |
| 300 ms each way (600 ms round trip) | 244 s | OK, no timeouts |
| connection broken halfway | | charger waits in the bootloader; rerun OK |

**For controllers that poll through a gateway:** leave a short pause (about 50 ms) between a reply and the next request. On our bench, requests sent the moment the previous reply arrived were sometimes lost; with the pause, none were. For normal control, a wired RS485 bus remains the better choice, see [Modbus register map](modbus-registers.md).
