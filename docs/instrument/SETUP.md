# Setup and configuration

## Platform assumptions

The production target is a Raspberry Pi with a graphical desktop, Tk support,
GPIO access, USB serial access, and network access to a Duet controller at
`192.168.10.2`. The main UI can run on another Linux workstation for development,
but mocked hardware behavior is component-specific.

The repository does not currently contain a requirements file or lockfile. The
dependencies below are inferred from imports in the source.

## Main Python environment

Use a Python version with Tkinter support. On Debian/Raspberry Pi OS, the system
packages commonly needed are:

```bash
sudo apt update
sudo apt install python3-tk python3-pip
```

Install the application and test dependencies for the system Python user:

```bash
python3 -m pip install --user --break-system-packages -r requirements.txt
```

The UI requirements deliberately constrain NumPy to the 1.x ABI because the
Raspberry Pi OS Matplotlib 3.6 package is compiled against NumPy 1.x. An
unconstrained NumPy 2.x makes Matplotlib fail with `_ARRAY_API not found` and
forces the slower Tk fallback plot. Verify the active combination with:

```bash
python3 -c "import numpy, matplotlib; from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg; print(numpy.__version__, matplotlib.__version__)"
```

On Raspberry Pi OS, install `RPi.GPIO` using the distribution package or a
version appropriate to the board. Without it, the single-position and
multi-position valve GPIO reads/writes use their built-in development mocks.

## StellarNet Python 3.9 bridge

Spectrometer operations deliberately run in a separate `python3.9` process
because the bundled StellarNet native driver targets that runtime/platform.
Both `gelp/hardware/spectrometers/worker_py39.py` and
`gelp/hardware/spectrometers/live_worker_py39.py` locate an executable literally
named `python3.9` on `PATH`.

Install `numpy`, `pandas`, and `openpyxl` into that Python 3.9 environment. Then
verify the bridge and driver compatibility:

```bash
python3.9 gelp/hardware/spectrometers/worker_py39.py --probe
```

The bundled driver directory contains binaries for several operating systems
and architectures. A binary being present does not guarantee it matches the
current Raspberry Pi architecture and Python ABI.

## Hardware configuration

### Peristaltic pump

The LabMate 4 adapter uses Modbus RTU with these settings:

| Setting | Value |
| --- | --- |
| Slave address | 1 |
| Baud rate | 9600 |
| Data bits | 8 |
| Parity | none |
| Stop bits | 1 |
| Timeout | 1 second |

The driver chooses the serial port in this order: `GELP_PUMP_PORT`, the port in
`config.json`, the compiled-in `/dev/serial/by-id/...` default, a matching
CP2102 USB identity, then a sole `/dev/ttyUSB*` device. The Settings page stores
per-channel tube ID, back angle, and direction. Flow mode and mL/min are fixed
by the current UI.

The user running GELP must have permission to open the serial device. Prefer a
stable `/dev/serial/by-id/` path over `/dev/ttyUSB0`, whose number can change
after reconnection.

### Duet controller

The active positioning and multi-position valve code sends HTTP requests to:

- `http://192.168.10.2/rr_gcode`
- `http://192.168.10.2/rr_reply`
- `http://192.168.10.2/rr_model`

Put the Raspberry Pi on a network that can reach that address. There is no
configuration setting or environment override for the address yet.

### GPIO

The five individual valves use BCM pins 17, 18, 27, 22, and 23. The
multi-position valve encoder uses BCM pins 5, 6, 16, and 26. Confirm the board,
voltage levels, output driver circuitry, and physical wiring before enabling
GPIO access.

### Spectrometers

The expected StellarNet device-ID mapping is:

| Device ID | Band (nm) |
| --- | --- |
| `18091809` | 200–300 |
| `20112409` | 300–400 |
| `20112419` | 400–500 |
| `20112429` | 500–600 |

Linux USB permissions may require installing or adapting
`docs/references/hardware/spectrometers/99-local.rules`, followed by reloading udev rules and
reconnecting the devices.

## Environment variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `GELP_UI_SCALE` | Tk scaling factor | `1.1` |
| `GELP_PUMP_PORT` | Override the pump serial device | value from `config.json` |
| `GELP_DEVICE_ID` | Override the identity sent with ingestion data | Raspberry Pi serial, machine ID, or generated fallback |
| `GELP_DEVICE_NAME` | Override the displayed/uploaded device name | saved config/hostname |
| `GELP_BIGQUERY_DATASET` | BigQuery dataset | `gelp_lab` |
| `GELP_BIGQUERY_MEASUREMENTS_TABLE` | BigQuery table | `measurements` |
| `GELP_BIGQUERY_BATCH_SECONDS` | Live write batch interval | `30` |
| `GELP_BIGQUERY_CREDENTIALS` | BigQuery service-account JSON path | repository `service_account.json` |
| `GELP_FIRESTORE_CREDENTIALS` | Firestore service-account JSON path | repository `service_account.json` |

Treat API keys and cloud credentials as secrets. `service_account.json` is
ignored by Git; do not place its contents in source, Markdown, other committed
files, or shell history.

## Configuration files

`config.json` is both configuration and UI-persisted state. Its active sections
are:

- `Peristaltic_Pump.port`, `channels`, `line_assignation`, and editable
  `compositions` for Blank and Pattern;
- `Spectrometer.output_directory`; and
- `Schedule_Testing.sequence` plus its saved name.

Back up the file before manual edits. The Settings page rewrites the pump
channel settings while preserving other top-level sections.

## Validate the installation

Run the tests without attached hardware:

```bash
pytest -q
```

Then start the integrated UI:

```bash
python3 main.py
```

Do not run standalone component demos on a connected production rig merely as
an import check; several `__main__` blocks actively home, move, pump, or switch
valves.
