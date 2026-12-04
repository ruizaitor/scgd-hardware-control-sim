# -*- coding: utf-8 -*-
import glob
import json
import os
import threading
import time

# Simulated Modbus RTU transport for the hardware-free desktop demo
MINIMALMODBUS_AVAILABLE = False

class _MockSerial:
    PARITY_NONE = None

    def __init__(self):
        self.baudrate = None
        self.bytesize = None
        self.parity = None
        self.stopbits = None
        self.timeout = None
        self.is_open = True
        self.port = "SIMULATED_PORT"

    def close(self):
        self.is_open = False


class _MockInstrument:
    def __init__(self, port, slave):
        self.port = port
        self.slave = slave
        self.serial = _MockSerial()
        self.serial.port = port
        self._registers = {}

    def read_register(self, register_address, functioncode=3):
        return self._registers.get(register_address, 0)

    def read_long(self, register_address, functioncode=3):
        return self._registers.get(register_address, 0)

    def read_registers(self, register_address, count):
        return [self._registers.get(register_address + i, 0) for i in range(count)]

    def write_register(self, register_address, value, functioncode=6):
        self._registers[register_address] = value

    def write_long(self, register_address, value, byteorder=0, signed=False, number_of_registers=2):
        self._registers[register_address] = value

    def write_registers(self, start_register, register_values):
        for i, v in enumerate(register_values):
            self._registers[start_register + i] = v


class _MinimalmodbusMock:
    Instrument = _MockInstrument
    MODE_RTU = 0
    serial = _MockSerial
    BYTEORDER_BIG = 0


minimalmodbus = _MinimalmodbusMock()

DEFAULT_COM_PORT = "SIMULATED_PORT"
PUMP_USB_VID = 0x10C4
PUMP_USB_PID = 0xEA60
PUMP_USB_SERIAL = "0001"
CONFIG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "config.json")
)

# Kept as a public module setting for legacy callers. New connections resolve
# this preference again so a USB reconnect can move ttyUSB0 -> ttyUSB1 safely.
com_port = DEFAULT_COM_PORT
minimalmodbus.BYTEORDER_BIG = getattr(minimalmodbus, 'BYTEORDER_BIG', 0)
instrument = None
_instrument_lock = threading.Lock()


def _configured_com_port():
    """Return the configured stable port, falling back to the module default."""
    environment_port = os.environ.get("GELP_PUMP_PORT", "").strip()
    if environment_port:
        return environment_port

    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
            config = json.load(config_file)
        configured = str(
            config.get("Peristaltic_Pump", {}).get("port", "")
        ).strip()
        if configured:
            return configured
    except (OSError, TypeError, ValueError):
        pass
    return com_port


def _matching_usb_ports():
    """Return simulated port candidates without probing host serial hardware."""
    return []


def _port_candidates():
    return [_configured_com_port() or DEFAULT_COM_PORT]


def _resolve_com_port(require_existing=False):
    candidates = _port_candidates()
    return candidates[0] if candidates else DEFAULT_COM_PORT


def _instrument_is_usable(device):
    if device is None:
        return False
    serial_device = getattr(device, "serial", None)
    if serial_device is None or getattr(serial_device, "is_open", True) is False:
        return False

    active_port = getattr(serial_device, "port", None)
    if (
        isinstance(active_port, str)
        and active_port.startswith("/dev/")
        and not os.path.exists(active_port)
    ):
        return False
    return True


def _close_instrument_unlocked():
    global instrument
    device = instrument
    instrument = None
    if device is not None:
        try:
            device.serial.close()
        except Exception:
            pass


def _get_instrument(force_reconnect=False):
    """Return a live instrument, rediscovering the USB port when necessary."""
    global instrument
    with _instrument_lock:
        if force_reconnect or not _instrument_is_usable(instrument):
            _close_instrument_unlocked()

        if instrument is None:
            selected_port = _resolve_com_port()
            device = minimalmodbus.Instrument(selected_port, 1)
            device.serial.baudrate = 9600
            device.serial.bytesize = 8
            device.serial.parity = minimalmodbus.serial.PARITY_NONE
            device.serial.stopbits = 1
            device.serial.timeout = 1.0
            device.mode = minimalmodbus.MODE_RTU
            instrument = device
            print(f"Peristaltic pump connected on {selected_port}")
    return instrument


def close_instrument():
    with _instrument_lock:
        _close_instrument_unlocked()


def _reconnect_after_error():
    """Discard a failed handle and briefly wait for USB re-enumeration."""
    close_instrument()
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if _resolve_com_port(require_existing=True) is not None:
            return
        time.sleep(0.2)

if not MINIMALMODBUS_AVAILABLE:
    print("Running peristaltic pump module in simulated mode")



REGISTER_OFFSETS = {
    "start": 0x00,
    "rate_direction": 0x01,
    "tube_id": 0x04,
    "back_angle": 0x05,
    "mode": 0x06,
    "flow_rate": 0x10,
    "flow_unit": 0x12,
}
register_dic = {
    str(channel): {
        name: 0x1000 + (channel - 1) * 0x100 + offset
        for name, offset in REGISTER_OFFSETS.items()
    }
    for channel in range(1, 5)
}
pump_command_lock = threading.RLock()

# Flow unit multipliers to mL/min
flow_unit_multipliers = {
    0: 1 / 1000,   # µL/min
    1: 1,          # mL/min
    2: 1000        # L/min
}

# Safe intermediate flow rates (in actual units)
safe_transition_values = {
    (0, 1): 40.0,     # µL/min → = 0.04 mL/min ✅ CAMBIO VALIDADO!
    (1, 0): 0.1,       # mL/min → = 100 µL/min ✅
    (1, 2): 0.05,      # mL/min → = 0.00005 L/min ✅
    (2, 1): 0.045      # L/min → = 45 mL/min ✅
}

# Paths for multi-step transitions
safe_unit_paths = {
    (0, 2): [1],      # µL → mL → L
    (2, 0): [1],      # L → mL → µL
    (0, 1): [],       # direct
    (1, 0): [],
    (1, 2): [],
    (2, 1): []
}


def is_flow_rate_valid(rate_raw, unit):
    """Check if a flow rate (in actual units) is valid — adjust min/max per your device"""
    rate = rate_raw / 1000  # base conversion
    if unit == 0:  # µL/min
        rate /= 1000
    elif unit == 2:  # L/min
        rate *= 1000
    return 0.032 <= rate <= 48

def convert_flow_rate(value, from_unit, to_unit):
    """Convert flow rate value from one unit to another"""
    ml_value = value * flow_unit_multipliers[from_unit]
    new_value = ml_value / flow_unit_multipliers[to_unit]
    return int(new_value * 1000)  # back to raw format (0.001 units)


def handle_flow_rate_and_unit_transition(channel_id, target_unit, target_flow_rate_raw):
    registers = register_dic[str(channel_id)]

    flow_block = read_registers(registers["flow_rate"])
    current_unit = flow_block[-1] if flow_block else None
    current_flow_rate_raw = read_long(registers["flow_rate"]) or 0

    print(f"Current unit: {current_unit}, Current flow (raw): {current_flow_rate_raw}")
    print(f"Target unit: {target_unit}, Target flow (raw): {target_flow_rate_raw}")

    if not is_flow_rate_valid(target_flow_rate_raw, target_unit):
        print("Target flow rate is out of range for selected unit.")
        return False

    # Case 1: Same unit — just validate and write flow rate
    if current_unit == target_unit:
        if current_flow_rate_raw == target_flow_rate_raw:
            print("Flow rate and unit already match; skipping redundant write.")
            return True
        return write_register_long(registers["flow_rate"], target_flow_rate_raw)

    # RPM is not dimensionally convertible to a volumetric unit. Since the
    # channel is stopped before configuration, replace flow + unit together.
    if current_unit == 3 or current_unit not in flow_unit_multipliers:
        print(f"Replacing non-volumetric/unknown unit {current_unit} with unit {target_unit}")
        return write_flow_rate_and_unit(registers["flow_rate"], target_flow_rate_raw, target_unit)

    # Get transition path
    path = safe_unit_paths.get((current_unit, target_unit))
    if path is None:
        print(f"No transition path defined from unit {current_unit} to {target_unit}")
        return False

    # Add the target unit at the end of the path
    full_path = [current_unit] + path + [target_unit]

    # Step through the path
    for i in range(len(full_path) - 1):
        from_unit = full_path[i]
        to_unit = full_path[i + 1]
        safe_value = safe_transition_values.get((from_unit, to_unit))

        if safe_value is None:
            print(f"No safe flow rate defined for transition {from_unit} -> {to_unit}")
            return False

        safe_raw = int(safe_value * 1000)
        print(f"Transitioning {from_unit} to {to_unit} using safe flow rate {safe_value} (raw: {safe_raw})")

        if not write_register_long(registers["flow_rate"], safe_raw):
            return False
        if not write_register(registers["flow_unit"], to_unit):
            return False

    # Final: Write target flow rate in target unit
    if not write_register_long(registers["flow_rate"], target_flow_rate_raw):
        return False
    print("Final flow rate written.")
    return True

def pump_chan_set_safe(chan_init_inst):
    print(f"pump_chan_set_safe on channel id {chan_init_inst.chan_id}")
    channel_registers = register_dic[str(chan_init_inst.chan_id)]

    # Do not change mechanical or flow configuration while running.
    if not write_register(channel_registers['start'], 0):
        return False

    # Write mode first
    if not write_register(channel_registers['mode'], chan_init_inst.mode):
        return False

    # Handle flow rate and unit safely
    transition_ok = handle_flow_rate_and_unit_transition(
        chan_init_inst.chan_id,
        chan_init_inst.flow_rate_unit,
        chan_init_inst.flow_rate
    )
    if not transition_ok:
        return False

    # Per-channel mechanical configuration
    if not write_register(channel_registers['tube_id'], chan_init_inst.tubing_id):
        return False
    if not write_register(channel_registers['back_angle'], chan_init_inst.back_angle):
        return False
    if not write_register(channel_registers['rate_direction'], chan_init_inst.rate_direction):
        return False
    return True

def _read_value(register_address, reader):
    address = f"0x{register_address:04x}"
    for attempt in range(2):
        try:
            value = reader(_get_instrument(force_reconnect=attempt > 0))
            print(f" Read {address}: {value}")
            return value
        except Exception as exc:
            if attempt == 0:
                print(f" Read {address} failed: {exc}; reconnecting and retrying")
                _reconnect_after_error()
            else:
                print(f" Error reading {address} after reconnect: {exc}")
    return None


def read_register(register_address):
    return _read_value(
        register_address,
        lambda device: device.read_register(register_address, functioncode=3),
    )


def read_long(register_address):
    return _read_value(
        register_address,
        lambda device: device.read_long(register_address, functioncode=3),
    )


def read_registers(register_address):
    return _read_value(
        register_address,
        lambda device: device.read_registers(register_address, 3),
    )


def _write_value(register_address, description, writer):
    address = f"0x{register_address:04x}"
    success = False
    for attempt in range(2):
        try:
            writer(_get_instrument(force_reconnect=attempt > 0))
            print(f" Wrote {description} to {address}")
            success = True
            break
        except Exception as exc:
            if attempt == 0:
                print(
                    f" Write {description} to {address} failed: {exc}; "
                    "reconnecting and retrying"
                )
                _reconnect_after_error()
            else:
                print(
                    f" Error writing {description} to {address} "
                    f"after reconnect: {exc}"
                )
    return success


def write_register(register_address, value):
    return _write_value(
        register_address,
        f"value {value}",
        lambda device: device.write_register(register_address, value, functioncode=6),
    )


def write_register_long(register_address, value):
    written = _write_value(
        register_address,
        f"value {value}",
        lambda device: device.write_long(
            register_address, value, byteorder=0, signed=False,
            number_of_registers=2,
        ),
    )
    if written:
        return True

    # LabMate4 applies this write but can answer with a non-standard register
    # count (4 instead of 2), which MinimalModbus reports as an exception.
    # Accept the command only when an independent readback proves it succeeded.
    readback = read_long(register_address)
    if readback == int(value):
        print(
            f" Verified value {value} at 0x{register_address:04x} "
            "after non-standard write response"
        )
        return True
    return False


def write_flow_rate_and_unit(register_address, flow_rate_raw, flow_unit):
    """Write the uint32 flow rate and uint16 unit as one protocol block."""
    values = [
        (int(flow_rate_raw) >> 16) & 0xFFFF,
        int(flow_rate_raw) & 0xFFFF,
        int(flow_unit),
    ]
    return _write_value(
        register_address,
        f"flow/unit block {values}",
        lambda device: device.write_registers(register_address, values),
    )



class chanInitFlowRateMode:
    def __init__(self, chan_id, speed_direction, prime_speed, tubing_id, back_angle, flow_rate,flow_rate_unit):
        self.chan_id = chan_id
        self.mode = 1
        self.rate_direction = speed_direction
        self.prime_speed = prime_speed
        self.tubing_id = tubing_id
        self.back_angle = back_angle
        self.flow_rate = flow_rate
        self.flow_rate_unit = flow_rate_unit



def pump_chan_set(chan_init_inst):

    print(f"pump_chan_set on channel id {chan_init_inst.chan_id}")

    channel_registers =  register_dic[str(chan_init_inst.chan_id)]

    if chan_init_inst.mode == 1:
        write_register(channel_registers['mode'], chan_init_inst.mode)
        time.sleep(0.25)
        write_register(channel_registers['flow_unit'], chan_init_inst.flow_rate_unit)
        time.sleep(0.25)
        write_register_long(channel_registers['tube_id'], chan_init_inst.tubing_id)
        time.sleep(0.25)
        write_register(channel_registers['rate_direction'], chan_init_inst.rate_direction)
        time.sleep(0.25)
        write_register_long(channel_registers['flow_rate'], chan_init_inst.flow_rate)
        time.sleep(0.25)


def is_current_config_equal(chan_init_inst):
    channel_registers = register_dic[str(chan_init_inst.chan_id)]

    flow_block = read_registers(channel_registers["flow_rate"])
    current_unit = flow_block[-1] if flow_block else None
    current_rate = read_long(channel_registers['flow_rate'])
    current_tube_id = read_register(channel_registers['tube_id'])
    current_back_angle = read_register(channel_registers['back_angle'])
    current_dir = read_register(channel_registers['rate_direction'])
    current_mode = read_register(channel_registers['mode'])

    print("\n")
    print("Current Setup")
    print("Current unit: ", current_unit)
    print("Current flow rate: ", current_rate)
    print("Current tube_id: ", current_tube_id)
    print("Current back angle: ", current_back_angle)
    print("Current direction: ", current_dir)
    print("Current mode: ", current_mode)


    matches = (
        current_unit == chan_init_inst.flow_rate_unit and
        current_rate == chan_init_inst.flow_rate and
        current_tube_id == chan_init_inst.tubing_id and
        current_back_angle == chan_init_inst.back_angle and
        current_dir == chan_init_inst.rate_direction and
        current_mode == chan_init_inst.mode
    )

    print(f"Config match: {'Yes' if matches else 'No'}")
    return matches


def pump_chan_configure_and_start(chan_init_inst):
    """Start a matching channel directly; otherwise configure it safely first."""
    with pump_command_lock:
        # Avoid stopping and rewriting a channel whose physical configuration
        # already matches the request. This is also the normal Manual-page path
        # after a previous stop.
        if is_current_config_equal(chan_init_inst):
            return pump_chan_init(chan_init_inst)

        if not pump_chan_set_safe(chan_init_inst):
            return False
        if not is_current_config_equal(chan_init_inst):
            return False
        return pump_chan_init(chan_init_inst)


def pump_chan_update_flow(chan_init_inst):
    """Update only the flow-rate register of a running channel."""
    if not is_flow_rate_valid(chan_init_inst.flow_rate, chan_init_inst.flow_rate_unit):
        return False

    channel_registers = register_dic[str(chan_init_inst.chan_id)]
    with pump_command_lock:
        flow_block = read_registers(channel_registers["flow_rate"])
        current_unit = flow_block[-1] if flow_block else None
        if current_unit != chan_init_inst.flow_rate_unit:
            print("Cannot change flow online while changing its unit")
            return False

        current_rate = read_long(channel_registers["flow_rate"])
        if current_rate == chan_init_inst.flow_rate:
            return True
        if not write_register_long(channel_registers["flow_rate"], chan_init_inst.flow_rate):
            return False
        return read_long(channel_registers["flow_rate"]) == chan_init_inst.flow_rate


def pump_chan_init(chan_init_inst):
    channel_registers = register_dic[str(chan_init_inst.chan_id)]
    with pump_command_lock:
        return write_register(channel_registers['start'], 1)


def pump_chan_stop(chan_init_inst):
    channel_registers = register_dic[str(chan_init_inst.chan_id)]
    with pump_command_lock:
        if not write_register(channel_registers['start'], 0):
            return False
        # An acknowledged write alone does not prove the physical controller
        # reports the channel stopped (particularly after reconnect/restart).
        return read_register(channel_registers['start']) == 0




def _quick_demo():
    channels = [
        chanInitFlowRateMode(channel, 1, 1, tube_id, 0, 5000, 1)
        for channel, tube_id in ((1, 229), (2, 185))
    ]
    try:
        for channel in channels:
            if not pump_chan_configure_and_start(channel):
                print(f"Unable to start channel {channel.chan_id}")
        time.sleep(5)
    finally:
        for channel in channels:
            pump_chan_stop(channel)
        close_instrument()


if __name__ == "__main__":
    _quick_demo()
