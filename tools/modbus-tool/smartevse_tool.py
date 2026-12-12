#!/usr/bin/env python3
"""EdgeTech charge controller tool: read and change the registers of the EdgeTech
charge controller (EVSE-C-3x32A) over Modbus.

Register map, scaling and state numbering: modbus-registers-2.10.27-beta.pdf
"""
import sys
import time
import os
import inspect
from datetime import datetime, timezone
from pymodbus.client import ModbusTcpClient, ModbusSerialClient

try:
    from pymodbus import __version__ as pymodbus_version
except ImportError:
    pymodbus_version = "unknown"

# =================================================================
# --- CONFIGURATION & CONSTANTS ---
# =================================================================

USAGE = """EdgeTech charge controller tool (EVSE-C-3x32A, firmware 2.10.27-beta)

Usage: python3 smartevse_tool.py <IP_or_SerialPort> [modbus_address] [baudrate]
  RTU example: python3 smartevse_tool.py /dev/ttyUSB0
  RTU example: python3 smartevse_tool.py COM3 2 19200
  TCP example: python3 smartevse_tool.py 192.168.1.50
  Bootloader : python3 smartevse_tool.py /dev/ttyUSB0 0xF0

modbus_address defaults to 1 (range 1..247, hex allowed, e.g. 0xF0 for bootloader).
baudrate applies to RTU mode and defaults to 9600 (19200 when driven by an EVSE-SC-02).

The charger leaves the factory at address 1. At address 1 it does not answer after boot,
only after a state change (press the button on the board, or plug in a car). For your own
controller, give the charger address 2 or higher via register 0x0200 (and save it).

Modbus TCP goes through a TCP-to-RTU gateway. That works for testing from a PC, but the
response is slower. EdgeTech site controllers need tight responses from the charger, so
they must be on a wired RS485 bus, not over Ethernet."""

TARGET = None
MODE = None
IP = None
SERIAL_PORT = None
SLAVE = 1
PORT = 502
BAUDRATE = 9600
MAGIC_CODE = 0x1234

# Key register addresses
MODBUS_ADDR_REG = 0x0200       # 512
REMOTE_MAX_CUR_REG = 0x0201    # 513
MAGIC_REG = 0x0202             # 514
CHALLENGE_REG = 0x0203         # 515
SETTINGS_REG = 0x0204          # 516
LED_REG = 0x0205               # 517
CONDITION_REG = 0x0206         # 518
UBRR_HOLDING_REG = 0x0207      # 519
CP_DISC_TIME_REG = 0x0208      # 520
TIME_BEF_CP_DISC_REG = 0x0209  # 521
CP_TYPE_REG = 0x020A           # 522
TIME_HIGH_REG = 0x0220         # 544 (2.10.27-beta)
TIME_LOW_REG = 0x0221          # 545 (2.10.27-beta)

SAVE_EEPROM_REG = 0x000A       # 10
FACTORY_DEF_REG = 0x000B       # 11
RESET_REG = 0x000C             # 12
BOOTLOADER_REG = 0x000D        # 13
CHALLENGE_RESP_REG = 0x000E    # 14
I2C_ERRORS_REG = 0x0011        # 17
QUIET_RESET_REG = 0x0012       # 18
COND_ANSWER_REG = 0x0013       # 19
COND_ADDR_REG = 0x0014         # 20
LOCK_LOCK_REG = 0x0015         # 21
UNLOCK_LOCK_REG = 0x0016       # 22
DISCONNECT_CP_REG = 0x0017     # 23
BOOTLOADER_VER_REG = 0x0500    # 1280
BOOTLOADER_ADDR = 0xF0         # 240

MIN_VALID_UNIX_TIME = 1672531200  # 2023-01-01 00:00:00 UTC

# (bit, short_name, pdf_name, description)
SETTINGS_BITS = [
    (0, "PHASES", "PHASES", "1-phase (0) or 3-phase (1)"),
    (1, "LOCK_STATE", "LOCK_STATE", "Cable lock behaviour"),
    (2, "DCL_MUST_BE_PRESENT", "DCL_MUST_BE_PRESENT", "Block charging unless RDC-DD is present"),
    (3, "MISUSE_LOCK", "MISUSE_LOCK_PORT_AS_CP_DISCONNECT", "Lock port drives CP-disconnect relay (overrides bit 5)"),
    (4, "AUTO_CP_DISC", "AUTO_CP_DISCONNECT", "Auto CP disconnect in state B (2.10.27+: only when >= 6 A offered)"),
    (5, "EV40_CP_DISC", "EV40_CP_DISCONNECT", "Software CP disconnect (no relay; variant in 0x020A H)"),
]

# =================================================================
# --- PYMODBUS VERSION COMPATIBILITY ---
# =================================================================

_ID_KW = None


def unit_kw(client):
    """Return the unit-id keyword argument as a dict, e.g. {'device_id': 1}."""
    global _ID_KW
    if _ID_KW is None:
        try:
            params = inspect.signature(client.read_input_registers).parameters
        except (TypeError, ValueError):
            params = {}
        _ID_KW = next(
            (n for n in ("device_id", "slave", "unit") if n in params),
            "device_id",
        )
    return {_ID_KW: SLAVE}


# =================================================================
# --- DECODING FUNCTIONS ---
# =================================================================

def decode_serial(regs):
    hex_str = " ".join(f"{r:04X}" for r in regs)
    raw_bytes = b"".join(r.to_bytes(2, "big") for r in regs)
    stripped = raw_bytes.rstrip(b"\x00")
    if stripped and all(32 <= b < 127 for b in stripped):
        return f"{stripped.decode('ascii')} ({hex_str})"
    return hex_str


def decode_fw(val):
    major = (val >> 12) & 0xF
    minor = (val >> 8) & 0xF
    patch = val & 0xFF
    return f"v{major}.{minor}.{patch} (0x{val:04X})"


def decode_ms_since_boot(regs):
    """Decode 64-bit MsSinceBoot across 4 registers (0x0006-0x0009)."""
    # Little-endian word order matches 32-bit Energy (0x010D-0x010E)
    ms = regs[0] | (regs[1] << 16) | (regs[2] << 32) | (regs[3] << 48)
    if regs[0] == 0 and regs[1] == 0 and (regs[2] or regs[3]):
        # Fallback if a firmware reports big-endian word order
        ms = (regs[0] << 48) | (regs[1] << 32) | (regs[2] << 16) | regs[3]
        suffix = " [BE]"
    else:
        suffix = ""
    secs, rem_ms = divmod(ms, 1000)
    mins, secs = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    days, hrs = divmod(hrs, 24)
    if days:
        dur = f"{days}d {hrs:02d}:{mins:02d}:{secs:02d}.{rem_ms:03d}"
    else:
        dur = f"{hrs:02d}:{mins:02d}:{secs:02d}.{rem_ms:03d}"
    return f"{ms} ms ({dur}){suffix}"


def decode_external_lock(val):
    if val == 0:
        return "Unlocked (0)"
    if val == 1:
        return "Locked (1)"
    if val == 0xFFFF:
        return "Lock port used as CP disconnect (0xFFFF)"
    return f"Unknown (0x{val:04X} / {val})"


def decode_split_bytes(val, name_h, name_l, decoder_h=str, decoder_l=str):
    h = (val >> 8) & 0xFF
    l = val & 0xFF
    return f"{name_h}: {decoder_h(h)} | {name_l}: {decoder_l(l)}"


def decode_error(val):
    if val == 0:
        return "No error"
    errors = {
        1: "Temperature too high",
        2: "Stuck relay",
        4: "Ground fault",
        8: "Max CP too low",
        16: "Min CP too high",
        32: "DC leakage detected",
        64: "I2C initialization failed",
        128: "I2C communication error",
    }
    return ", ".join(name for bit, name in errors.items() if val & bit)


def decode_state(val):
    states = {1: "A", 2: "B", 3: "C", 4: "D"}
    return states.get(val, f"Unknown ({val})")


def decode_current(val):
    return f"{val / 256.0:.2f} A"


def decode_voltage(val):
    return f"{val / 256.0:.1f} V"


def decode_energy(val):
    return f"{val / 256.0:.2f} kWh"


def decode_energy_32(regs):
    raw = (regs[1] << 16) | regs[0]
    return decode_energy(raw)


def decode_options(val):
    mode = "32 A" if (val >> 1) & 1 else "16 A"
    rdc = "enabled" if (val & 1) else "disabled"
    return f"Mode: {mode}, RDC-DD: {rdc} (0x{val:04X})"


def decode_ubrr(val):
    known = {0x67: "9600 baud", 0x33: "19200 baud"}
    if val in known:
        return f"0x{val:04X} ({val}, {known[val]})"
    return f"0x{val:04X} ({val})"


def decode_plc_session(regs):
    if all(r == 0 for r in regs):
        return "No session data (all 0x0000)"
    return " ".join(f"{r:04X}" for r in regs)


def decode_bootloader_ver(val):
    if val == 0:
        return "0 (application address)"
    return decode_fw(val)


def decode_magic(val):
    if val == MAGIC_CODE:
        return f"Unlocked (0x{val:04X})"
    return f"Locked (0x{val:04X} / {val})"


def decode_settings_bits(val):
    bits = [short for bit, short, _, _ in reversed(SETTINGS_BITS) if val & (1 << bit)]
    labels = ", ".join(bits) if bits else "None"
    return f"{labels} (0x{val:04X} / {val})"


def decode_led(val):
    if val == 0:
        return "Onboard GRB LED (0)"
    if val == 1:
        return "Addressable LED strip, 36 LEDs (1)"
    return f"Unknown ({val})"


def decode_cp_type(val):
    return {0: "Normal (0)", 1: "A1/B1 (1)"}.get(val, f"Unknown ({val})")


def decode_cp_disc_type(val):
    return {0: "EV40 (0)", 1: "343S (1)"}.get(val, f"Unknown ({val})")


def decode_unix_time(regs):
    """Decode 32-bit UTC Unix time from TimeHigh (0x0220) and TimeLow (0x0221)."""
    ts = (regs[0] << 16) | regs[1]
    if ts == 0:
        return "Never set (0)"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return f"{dt} ({ts})"


# =================================================================
# --- REGISTER MAPS ---
# Each entry: start_addr: (label, register_count, decoder)
# For count == 1, decoder receives int; for count > 1, decoder receives list[int].
# =================================================================

INPUT_REGISTERS = {
    0x0000: ("SerialNumber (0x0000-0x0004)", 5, decode_serial),
    0x0005: ("FirmwareVersion (0x0005)", 1, decode_fw),
    0x0006: ("MsSinceBoot (0x0006-0x0009)", 4, decode_ms_since_boot),
    0x0010: ("ExternalLock (0x0010)", 1, decode_external_lock),
    0x0100: ("MinPilot (0x0100)", 1, str),
    0x0101: ("MaxPilot (0x0101)", 1, str),
    0x0102: (
        "Current Rating (0x0102)",
        1,
        lambda x: decode_split_bytes(x, "Adv", "Cable", lambda v: f"{v} A", lambda v: f"{v} A"),
    ),
    0x0103: (
        "Status & Error (0x0103)",
        1,
        lambda x: decode_split_bytes(x, "Err", "State", decode_error, decode_state),
    ),
    0x0104: ("Temperature (0x0104)", 1, lambda x: f"{x} °C"),
    0x0105: ("CurrentL1 (0x0105)", 1, decode_current),
    0x0106: ("CurrentL2 (0x0106)", 1, decode_current),
    0x0107: ("CurrentL3 (0x0107)", 1, decode_current),
    0x0108: ("EnergySession (0x0108)", 1, decode_energy),
    0x0109: ("VoltageL1 (0x0109)", 1, decode_voltage),
    0x010A: ("VoltageL2 (0x010A)", 1, decode_voltage),
    0x010B: ("VoltageL3 (0x010B)", 1, decode_voltage),
    0x010C: ("Options (0x010C)", 1, decode_options),
    0x010D: ("Energy (0x010D-0x010E)", 2, decode_energy_32),
    0x010F: ("EnergySessionL1 (0x010F)", 1, decode_energy),
    0x0110: ("EnergySessionL2 (0x0110)", 1, decode_energy),
    0x0111: ("EnergySessionL3 (0x0111)", 1, decode_energy),
    0x0112: ("EarthQuality (0x0112)", 1, str),
    0x0113: ("UBRR (0x0113)", 1, decode_ubrr),
    0x0120: ("PlcSession (0x0120-0x0129)", 10, decode_plc_session),
    0x0500: ("BootloaderVer (0x0500)", 1, decode_bootloader_ver),
}

HOLDING_REGISTERS = {
    0x0200: ("ModbusAddr & Disc (0x0200)", 1, lambda x: decode_split_bytes(x, "Disc", "Addr")),
    0x0201: (
        "RemoteMaxCurrent (0x0201)",
        1,
        lambda x: decode_split_bytes(x, "NextSec", "Cur", lambda v: f"{v} A", lambda v: f"{v} A"),
    ),
    0x0202: ("MagicResetCode (0x0202)", 1, decode_magic),
    0x0203: ("Challenge (0x0203)", 1, lambda x: f"0x{x:04X} ({x})"),
    0x0204: ("Settings (0x0204)", 1, decode_settings_bits),
    0x0205: ("Led (0x0205)", 1, decode_led),
    0x0206: ("Condition (0x0206)", 1, lambda x: f"0x{x:04X} ({x})"),
    0x0207: ("UBRR (0x0207)", 1, decode_ubrr),
    0x0208: ("CPDisconnectTime (0x0208)", 1, lambda x: f"{x} ms"),
    0x0209: ("TimeBefCPDiscon (0x0209)", 1, lambda x: f"{x} ms"),
    0x020A: (
        "CPType & DiscTyp (0x020A)",
        1,
        lambda x: decode_split_bytes(x, "DiscTyp", "CPTyp", decode_cp_disc_type, decode_cp_type),
    ),
    0x0220: ("Time UTC (0x0220-0x0221)", 2, decode_unix_time),
}

# Action input registers (fc 4) that trigger side effects — never polled on dashboard refresh.
# Note: 0x000F (EnableTestMode) is marked "Not used" in the spec.
# (reg, name, protected, confirm, description, response_decoder)
ACTION_REGISTERS = [
    (
        SAVE_EEPROM_REG,
        "SaveEEPROM",
        True,
        False,
        "Persist settings to EEPROM",
        lambda v: "Saved (0x0000)" if v == 0 else ("Unlock missed (0xFFFF)" if v == 0xFFFF else f"0x{v:04X} ({v})"),
    ),
    (
        FACTORY_DEF_REG,
        "FactoryDefaults",
        True,
        True,
        "Reset all settings to factory defaults",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        RESET_REG,
        "Reset",
        True,
        False,
        "Restart the application",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        BOOTLOADER_REG,
        "EnterBootloader",
        True,
        True,
        "Enter bootloader (address 0xF0)",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        CHALLENGE_RESP_REG,
        "ChallengeResponse",
        False,
        False,
        "Verify magic code",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        I2C_ERRORS_REG,
        "I2cErrors",
        False,
        False,
        "Read and reset internal I2C error count",
        lambda v: f"{v} errors (counter reset)",
    ),
    (
        QUIET_RESET_REG,
        "QuietReset",
        False,
        False,
        "Reset without a CP glitch",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        COND_ANSWER_REG,
        "ConditionalAnswer",
        False,
        False,
        "Conditional response",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        COND_ADDR_REG,
        "ConditionalAddress",
        False,
        False,
        "Conditional address response",
        lambda v: f"0x{v:04X} ({v})",
    ),
    (
        LOCK_LOCK_REG,
        "LockLock",
        False,
        False,
        "Engage the cable lock",
        lambda v: "Locked (1)" if v == 1 else ("Lock port used as CP disconnect (0xFFFF)" if v == 0xFFFF else f"0x{v:04X} ({v})"),
    ),
    (
        UNLOCK_LOCK_REG,
        "UnlockLock",
        False,
        False,
        "Disengage the cable lock",
        lambda v: "Unlocked (0)" if v == 0 else ("Lock port used as CP disconnect (0xFFFF)" if v == 0xFFFF else f"0x{v:04X} ({v})"),
    ),
    (
        DISCONNECT_CP_REG,
        "DisconnectCP",
        False,
        False,
        "Momentary CP disconnect (EV wake-up in state B)",
        lambda v: "Triggered (1)" if v == 1 else ("Not configured: settings bits 3 & 5 both off (0xFFFF)" if v == 0xFFFF else f"0x{v:04X} ({v})"),
    ),
]

# =================================================================
# --- CLIENT & IO HELPERS ---
# =================================================================

def clear_screen():
    os.system('clear' if os.name == 'posix' else 'cls')


def get_client():
    if MODE == 'TCP':
        return ModbusTcpClient(IP, port=PORT, timeout=2)
    elif MODE == 'RTU':
        return ModbusSerialClient(
            port=SERIAL_PORT,
            baudrate=BAUDRATE,
            timeout=1,
            parity='N',
            stopbits=1,
            bytesize=8,
        )
    print(f"❌ Unknown mode: {MODE}")
    sys.exit(1)


def format_reg_col(reg_addr, count):
    if count == 1:
        return f"Reg {reg_addr:<4} / 0x{reg_addr:04X}"
    end = reg_addr + count - 1
    return f"Reg {reg_addr}-{end} / 0x{reg_addr:04X}-0x{end:04X}"


def read_and_print_block(client, name, reg_map, is_holding=False):
    print(f"\n[ {name} ]")
    print(f"{'Register name':<30} | {'Value':<56} | {'Register (Dec / Hex)'}")
    print("-" * 120)

    failures = 0
    last_settings = None

    for reg_addr, (desc, count, decoder) in sorted(reg_map.items()):
        if is_holding:
            res = client.read_holding_registers(address=reg_addr, count=count, **unit_kw(client))
        else:
            res = client.read_input_registers(address=reg_addr, count=count, **unit_kw(client))

        reg_col = format_reg_col(reg_addr, count)

        if res.isError():
            failures += 1
            print(f"{desc:<30} | {'❌ Error (Timeout / Not implemented)':<56} | {reg_col}")
            continue

        raw = res.registers[0] if count == 1 else list(res.registers[:count])
        if is_holding and reg_addr == SETTINGS_REG:
            last_settings = raw

        try:
            decoded_val = decoder(raw)
        except Exception:
            decoded_val = f"Error decoding (Raw: {raw})"

        print(f"{desc:<30} | {str(decoded_val):<56} | {reg_col}")

    if failures and SLAVE == 1:
        print("\nNo answer: at address 1 the charger only answers after a state change")
        print("(press the button on the board, or plug in a car). For your own controller,")
        print("give the charger address 2 or higher via register 0x0200 (and save it).")

    return last_settings


def run_dashboard():
    clear_screen()
    client = get_client()
    if not client.connect():
        print(f"\n❌ Connection to {TARGET} failed! (Detected Mode: {MODE})")
        return None

    mode_info = f"{MODE} @ {BAUDRATE} 8N1" if MODE == 'RTU' else MODE
    print("=" * 120)
    print(f" ⚡ EdgeTech charge controller tool - Target: {TARGET} ({mode_info}), Modbus address {SLAVE} (0x{SLAVE:02X})")
    if MODE == 'TCP':
        print(" Modbus TCP via a TCP-to-RTU gateway: fine for testing, but slower. Site controllers need a wired RS485 bus.")
    print(f" pymodbus {pymodbus_version} - using {list(unit_kw(client))[0]}= | Magic unlock code: 0x{MAGIC_CODE:04X}")
    print("=" * 120)

    if SLAVE == BOOTLOADER_ADDR:
        bootloader_map = {BOOTLOADER_VER_REG: INPUT_REGISTERS[BOOTLOADER_VER_REG]}
        read_and_print_block(client, "BOOTLOADER (Address 0xF0, fc=4)", bootloader_map, is_holding=False)
        print("\nNote: Firmware page flashing uses fc 0x10 (FlashPage, 64-register pages).")
        current_settings = None
    else:
        read_and_print_block(client, "METRICS & STATUS (Input Registers fc=4)", INPUT_REGISTERS, is_holding=False)
        current_settings = read_and_print_block(
            client,
            "CONFIGURATION (Holding Registers fc=3/6/16)",
            HOLDING_REGISTERS,
            is_holding=True,
        )

    print("=" * 120)
    client.close()
    return current_settings


def read_holding_single(reg):
    client = get_client()
    if not client.connect():
        return None
    res = client.read_holding_registers(address=reg, count=1, **unit_kw(client))
    client.close()
    if res.isError():
        return None
    return res.registers[0]


def set_config(reg, new_value, protected=False):
    client = get_client()
    if not client.connect():
        print("❌ Connection error while writing.")
        time.sleep(1.5)
        return False

    kw = unit_kw(client)
    if protected:
        print(f"\nUnlocking protected write: 0x{MAGIC_CODE:04X} -> 0x{MAGIC_REG:04X}...")
        u_res = client.write_register(address=MAGIC_REG, value=MAGIC_CODE, **kw)
        if u_res.isError():
            print(f"❌ Error writing magic code 0x{MAGIC_CODE:04X} to 0x{MAGIC_REG:04X}.")
            client.close()
            time.sleep(1.5)
            return False

    print(f"Writing value {new_value} (0x{new_value:04X}) to Register {reg} (0x{reg:04X})...")
    res = client.write_register(address=reg, value=new_value, **kw)
    client.close()
    if res.isError():
        print("❌ Error writing.")
        time.sleep(1.5)
        return False

    print("✅ Successfully written to RAM.")
    time.sleep(1.5)
    return True


def write_unix_time(unix_ts):
    """Write 32-bit UTC Unix time to 0x0220 (TimeHigh) and 0x0221 (TimeLow)."""
    if unix_ts < MIN_VALID_UNIX_TIME:
        print(f"⚠️ Firmware ignores timestamps before 2023-01-01 ({MIN_VALID_UNIX_TIME}).")
    high = (unix_ts >> 16) & 0xFFFF
    low = unix_ts & 0xFFFF

    client = get_client()
    if not client.connect():
        print("❌ Connection error while writing time.")
        time.sleep(1.5)
        return False

    kw = unit_kw(client)
    dt = datetime.fromtimestamp(unix_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"\nWriting UTC time {dt} ({unix_ts}) -> 0x0220=0x{high:04X}, 0x0221=0x{low:04X}...")

    # Try single fc 16 transaction first, fall back to fc 6 (0x0220 then 0x0221)
    res = client.write_registers(address=TIME_HIGH_REG, values=[high, low], **kw)
    if res.isError():
        print("fc 16 write failed; falling back to fc 6 (0x0220 then 0x0221)...")
        r_hi = client.write_register(address=TIME_HIGH_REG, value=high, **kw)
        r_lo = client.write_register(address=TIME_LOW_REG, value=low, **kw) if not r_hi.isError() else r_hi
        ok = not r_lo.isError()
    else:
        ok = True

    client.close()
    if ok:
        print("✅ Time updated (RAM only; not saved in EEPROM).")
    else:
        print("❌ Error writing time registers.")
    time.sleep(1.5)
    return ok


def execute_action(action_reg, protected=False, response_decoder=None):
    """Trigger an Input Register action (fc 4), optionally unlocking 0x0202 first."""
    client = get_client()
    if not client.connect():
        print("❌ Connection error.")
        time.sleep(1.5)
        return None

    kw = unit_kw(client)
    if protected:
        print(f"\nUnlocking protected action: 0x{MAGIC_CODE:04X} -> 0x{MAGIC_REG:04X}...")
        w_res = client.write_register(address=MAGIC_REG, value=MAGIC_CODE, **kw)
        if w_res.isError():
            print(f"❌ Error writing magic code 0x{MAGIC_CODE:04X} to 0x{MAGIC_REG:04X}.")
            client.close()
            time.sleep(1.5)
            return None

    print(f"Sending read trigger to Input Register {action_reg} (0x{action_reg:04X})...")
    r_res = client.read_input_registers(address=action_reg, count=1, **kw)
    client.close()

    if r_res.isError():
        print("❌ Error triggering action (or device reset before replying).")
        time.sleep(1.5)
        return None

    status = r_res.registers[0]
    if response_decoder:
        print(f"✅ Response: {response_decoder(status)} (raw: 0x{status:04X} / {status})")
    else:
        print(f"✅ Command sent! Response: 0x{status:04X} ({status})")
    time.sleep(1.5)
    return status


def save_eeprom():
    """Unlock with magic code -> 0x0202, then immediately read 0x000A."""
    status = execute_action(
        SAVE_EEPROM_REG,
        protected=True,
        response_decoder=lambda v: (
            "EEPROM saved (0x0000)"
            if v == 0
            else ("Unlock missed (0xFFFF)" if v == 0xFFFF else f"Unexpected status 0x{v:04X}")
        ),
    )
    return status == 0


# =================================================================
# --- INTERACTIVE EDITORS ---
# =================================================================

def edit_settings_interactive(initial_value):
    value = read_holding_single(SETTINGS_REG)
    if value is None:
        value = initial_value
    if value is None:
        print("❌ Could not read Reg 516 (0x0204).")
        time.sleep(1.5)
        return

    valid_bits = {bit for bit, _, _, _ in SETTINGS_BITS}

    while True:
        clear_screen()
        print("EDIT Settings (Reg 516 / 0x0204)")
        print("-" * 92)
        print(f"Current value: 0x{value:04X} ({value}) | bin: {value:016b}\n")

        for bit, _, pdf_name, desc in SETTINGS_BITS:
            state = "ON " if (value & (1 << bit)) else "off"
            print(f"  [{bit}] {state}  {pdf_name:<34} (0x{1 << bit:04X}) - {desc}")

        upper_bits = value & ~0x003F
        if upper_bits:
            print(f"\n  Preserved upper bits: 0x{upper_bits:04X}")
        if (value & (1 << 3)) and (value & (1 << 5)):
            print("\n  Note: Bit 3 (MISUSE_LOCK_PORT_AS_CP_DISCONNECT) overrides Bit 5 (EV40_CP_DISCONNECT).")

        print("\n  [m] Enter raw value (dec/0xHEX)   [w] Write to RAM   [s] Write + SaveEEPROM   [c] Cancel")
        cmd = input("\nToggle bit (e.g. 4 or 0 3) or action: ").strip().lower()

        if cmd == 'c':
            return
        if cmd == 'm':
            try:
                raw = int(input("Enter raw value for 0x0204 (e.g. 9 or 0x0009): "), 0)
                if not 0 <= raw <= 0xFFFF:
                    raise ValueError
                value = raw
            except ValueError:
                print("❌ Invalid 16-bit value.")
                time.sleep(1)
            continue
        if cmd in ('w', 's'):
            if set_config(SETTINGS_REG, value) and cmd == 's':
                save_eeprom()
            return

        tokens = cmd.replace(',', ' ').split()
        try:
            chosen = [int(t) for t in tokens]
        except ValueError:
            print("❌ Invalid input.")
            time.sleep(1)
            continue

        if not chosen or any(b not in valid_bits for b in chosen):
            print("❌ Use bit numbers 0..5.")
            time.sleep(1)
            continue

        for b in chosen:
            value ^= (1 << b)


def prompt_int(prompt_text, min_val, max_val):
    raw = input(prompt_text).strip()
    if not raw:
        return None
    val = int(raw, 0)
    if not min_val <= val <= max_val:
        raise ValueError(f"Must be between {min_val} and {max_val}")
    return val


def edit_config_menu(current_settings):
    global MAGIC_CODE
    while True:
        clear_screen()
        print("EDIT CONFIGURATION (Holding Registers 0x0200-0x020A, 0x0220-0x0221)")
        print("-" * 80)
        print(" [1]  0x0200  ModbusAddress (Protected; 1..247)")
        print(" [2]  0x0201  RemoteMaxCurrent (L: amps, H: next-second failsafe amps)")
        print(" [3]  0x0202  MagicResetCode (change magic code / tool unlock code)")
        print(" [4]  0x0203  Challenge (challenge-response value)")
        print(" [5]  0x0204  Settings bitfield (interactive editor)")
        print(" [6]  0x0205  Led (0 = onboard GRB LED, 1 = addressable LED strip)")
        print(" [7]  0x0206  Condition (conditional response)")
        print(" [8]  0x0207  UBRR (baud-rate register: 0x67 = 9600, 0x33 = 19200)")
        print(" [9]  0x0208  CPDisconnectTime (ms, default 3000)")
        print(" [10] 0x0209  TimeBeforeCPDisconnect (ms, default 30000)")
        print(" [11] 0x020A  CPType (L: Normal/A1-B1) & CPDisconnectType (H: EV40/343S)")
        print(" [12] 0x0220  Time UTC (2.10.27-beta: TimeHigh/TimeLow Unix seconds)")
        print(" [r]  Write arbitrary Holding Register (dec or 0xHEX)")
        print(" [s]  Save to EEPROM (0x0202 -> 0x000A)")
        print(" [b]  Back")

        choice = input("\nSelect register to edit: ").strip().lower()
        if choice == 'b':
            return
        if choice == 's':
            save_eeprom()
            continue

        try:
            if choice == '1':
                addr = prompt_int("New ModbusAddress (1..247, empty to cancel): ", 1, 247)
                if addr is not None:
                    if set_config(MODBUS_ADDR_REG, addr, protected=True):
                        print("Note: Save to EEPROM (0x000A) to persist the new Modbus address.")
                        time.sleep(1.5)

            elif choice == '2':
                cur = prompt_int("RemoteMaxCurrent in Amps (0..255, 0 stops charging): ", 0, 255)
                if cur is not None:
                    nxt = prompt_int("RemoteMaxCurrentNextSecond in Amps (0..255, Enter for 0): ", 0, 255)
                    nxt = 0 if nxt is None else nxt
                    set_config(REMOTE_MAX_CUR_REG, (nxt << 8) | cur)

            elif choice == '3':
                print(f"Current tool unlock code: 0x{MAGIC_CODE:04X}")
                sub = input("  [w] Write to 0x0202 on charger   [t] Set tool's local unlock code only: ").strip().lower()
                code = prompt_int("Magic code (0..0xFFFF, e.g. 0x1234): ", 0, 0xFFFF)
                if code is not None:
                    if sub == 'w':
                        if set_config(MAGIC_REG, code):
                            MAGIC_CODE = code
                    elif sub == 't':
                        MAGIC_CODE = code
                        print(f"✅ Local tool unlock code set to 0x{MAGIC_CODE:04X}.")
                        time.sleep(1)

            elif choice == '4':
                val = prompt_int("Challenge value (0..0xFFFF): ", 0, 0xFFFF)
                if val is not None:
                    set_config(CHALLENGE_REG, val)

            elif choice == '5':
                edit_settings_interactive(current_settings)

            elif choice == '6':
                val = prompt_int("Led mode (0 = onboard GRB LED, 1 = addressable 36-LED strip): ", 0, 1)
                if val is not None:
                    set_config(LED_REG, val)

            elif choice == '7':
                val = prompt_int("Condition value (0..0xFFFF): ", 0, 0xFFFF)
                if val is not None:
                    set_config(CONDITION_REG, val)

            elif choice == '8':
                print("Common UBRR values: 0x67 (103) = 9600 baud, 0x33 (51) = 19200 baud")
                val = prompt_int("UBRR value (0..0xFFFF): ", 0, 0xFFFF)
                if val is not None:
                    set_config(UBRR_HOLDING_REG, val)

            elif choice == '9':
                val = prompt_int("CPDisconnectTime in ms (default 3000, 0..65535): ", 0, 0xFFFF)
                if val is not None:
                    set_config(CP_DISC_TIME_REG, val)

            elif choice == '10':
                val = prompt_int("TimeBeforeCPDisconnect in ms (default 30000, 0..65535): ", 0, 0xFFFF)
                if val is not None:
                    set_config(TIME_BEF_CP_DISC_REG, val)

            elif choice == '11':
                cur = read_holding_single(CP_TYPE_REG)
                if cur is not None:
                    print(
                        f"Current 0x020A: {decode_split_bytes(cur, 'DiscTyp', 'CPTyp', decode_cp_disc_type, decode_cp_type)}"
                    )
                cp_typ = prompt_int("CPType low byte (0 = Normal, 1 = A1/B1): ", 0, 1)
                if cp_typ is not None:
                    disc_typ = prompt_int("CPDisconnectType high byte (0 = EV40, 1 = 343S): ", 0, 1)
                    if disc_typ is not None:
                        set_config(CP_TYPE_REG, (disc_typ << 8) | cp_typ)

            elif choice == '12':
                now_ts = int(time.time())
                now_str = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                print(f"Current system UTC time: {now_str} ({now_ts})")
                raw = input("Enter 'n' for now, a Unix timestamp (seconds), or empty to cancel: ").strip().lower()
                if raw == 'n':
                    write_unix_time(now_ts)
                elif raw:
                    ts = int(raw, 0)
                    if not 0 <= ts <= 0xFFFFFFFF:
                        raise ValueError("Timestamp must fit in unsigned 32-bit integer")
                    write_unix_time(ts)

            elif choice == 'r':
                reg = prompt_int("Holding register address (dec or 0xHEX): ", 0, 0xFFFF)
                if reg is not None:
                    val = prompt_int(f"Value for 0x{reg:04X} (0..0xFFFF): ", 0, 0xFFFF)
                    if val is not None:
                        prot = input("Unlock protected write (0x0202) first? [y/N]: ").strip().lower() == 'y'
                        set_config(reg, val, protected=prot)

        except ValueError as exc:
            print(f"❌ Invalid input: {exc}")
            time.sleep(1.5)


def system_actions_menu():
    while True:
        clear_screen()
        print("SYSTEM & LOCK ACTIONS (Input Register Triggers fc=4)")
        print("-" * 92)
        for idx, (reg, name, protected, _, desc, _) in enumerate(ACTION_REGISTERS, start=1):
            prot_tag = "[Protected]" if protected else "           "
            print(f" [{idx:>2}] 0x{reg:04X} ({reg:<2}) {prot_tag} {name:<18} - {desc}")
        print(" [b]  Back")

        choice = input("\nSelect action: ").strip().lower()
        if choice == 'b':
            return

        try:
            idx = int(choice)
            if not 1 <= idx <= len(ACTION_REGISTERS):
                raise ValueError
        except ValueError:
            print("❌ Invalid selection.")
            time.sleep(1)
            continue

        reg, name, protected, confirm, desc, decoder = ACTION_REGISTERS[idx - 1]
        if confirm:
            ans = input(f"⚠️ Confirm {name} (0x{reg:04X}: {desc})? Type 'yes' to proceed: ").strip().lower()
            if ans != 'yes':
                print("Cancelled.")
                time.sleep(1)
                continue

        execute_action(reg, protected=protected, response_decoder=decoder)


# =================================================================
# --- CLI ENTRYPOINT ---
# =================================================================

def parse_args(argv):
    global TARGET, MODE, IP, SERIAL_PORT, SLAVE, BAUDRATE

    if len(argv) < 2 or argv[1] in ('-h', '--help'):
        print(USAGE)
        sys.exit(1)

    TARGET = argv[1]
    if TARGET.startswith('/dev/') or TARGET.lower().startswith('com') or TARGET.lower().startswith('tty'):
        MODE = 'RTU'
        SERIAL_PORT = TARGET
        IP = None
    else:
        MODE = 'TCP'
        IP = TARGET
        SERIAL_PORT = None

    SLAVE = 1
    if len(argv) >= 3:
        try:
            SLAVE = int(argv[2], 0)
        except ValueError:
            print(f"Invalid Modbus address: {argv[2]}")
            sys.exit(1)
        if not 1 <= SLAVE <= 247:
            print(f"Modbus address must be 1..247, got {SLAVE}")
            sys.exit(1)

    BAUDRATE = 9600
    if len(argv) >= 4:
        try:
            BAUDRATE = int(argv[3], 0)
        except ValueError:
            print(f"Invalid baudrate: {argv[3]}")
            sys.exit(1)
        if BAUDRATE <= 0:
            print(f"Baudrate must be positive, got {BAUDRATE}")
            sys.exit(1)


def main():
    parse_args(sys.argv)

    while True:
        current_settings = run_dashboard()

        print("\nACTIONS:")
        print(" [1] Edit Settings bits interactively (Reg 516 / 0x0204)")
        print(" [2] Edit Configuration registers (0x0200-0x020A, 0x0220-0x0221)")
        print(" [3] Save to EEPROM (unlock 0x0202 -> read 0x000A)")
        print(" [4] Reboot charger (Protected Reset -> unlock 0x0202 -> read 0x000C)")
        print(" [5] Disconnect CP (EV wake-up -> read 0x0017)")
        print(" [6] All System & Lock Actions (FactoryDefaults, QuietReset, Lock/Unlock, I2cErrors, ...)")
        print(" [r] Reload view")
        print(" [q] Quit")

        choice = input("\nSelect an action: ").strip().lower()

        if choice == '1':
            edit_settings_interactive(current_settings)
        elif choice == '2':
            edit_config_menu(current_settings)
        elif choice == '3':
            save_eeprom()
        elif choice == '4':
            execute_action(RESET_REG, protected=True)
        elif choice == '5':
            disc_entry = next(e for e in ACTION_REGISTERS if e[0] == DISCONNECT_CP_REG)
            execute_action(DISCONNECT_CP_REG, protected=False, response_decoder=disc_entry[5])
        elif choice == '6':
            system_actions_menu()
        elif choice == 'r':
            continue
        elif choice == 'q':
            print("\nQuit.")
            break


if __name__ == '__main__':
    main()
