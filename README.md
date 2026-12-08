# agilent-82357

A [pyvisa](https://github.com/pyvisa/pyvisa) backend for the
Agilent/Keysight 82357A and 82357B USB/GPIB adapters, in user space on
[pyusb](https://github.com/pyusb/pyusb): no kernel module, no
linux-gpib.

Agilent publishes no description of the adapters' USB protocol.  The
backend is written from a disassembly of both adapters' firmware.
[docs/agilent_82357_protocol.md](docs/agilent_82357_protocol.md)
describes the firmware, its hardware and the protocol, each fact with
its source (most often firmware addresses) and how sure it is;
[tools/agilent_82357_listing.py](tools/agilent_82357_listing.py) prints
the annotated disassembly (needs `dis51`).

The docstrings are the reference, rendered at
<https://charlieh0tel.github.io/agilent-82357/>: `highlevel` for the
backend, `adapter` for the USB side and protocol.

## Install

```sh
pip install agilent-82357
```

Needs Python 3.11 or later and libusb 1.0 (Debian: `libusb-1.0-0`).

Tested on Linux only.  Windows should work with small changes: bind
WinUSB (e.g. with Zadig) to both of the adapter's USB IDs, without and
with firmware, and put libusb-1.0 where pyusb finds it.

### udev rule (Linux)

Users other than root need access to vendor `0957`, products `0007` and
`0107` (82357A without and with firmware) and `0518` and `0718`
(82357B).  For example, in `/etc/udev/rules.d/99-agilent-82357.rules`:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0007", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0107", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0518", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0718", GROUP="plugdev", MODE="0660"
```

then, as root, `udevadm control --reload && udevadm trigger`.

## Use

```python
import pyvisa

manager = pyvisa.ResourceManager("@agilent82357")
try:
    instrument = manager.open_resource("GPIB0::22::INSTR")
    print(instrument.query("*IDN?"))
finally:
    manager.close()
```

Resources are `GPIB<board>::<address>::INSTR` and `GPIB<board>::INTFC`.
The adapter is system controller at address 21, with REN asserted,
until the resource manager closes.

Boards are numbered from 0 in adapter serial number order.  To pin
them, name the serial numbers before the `@`
(`"GPIB0=MY64433027,GPIB1=MY51234567@agilent82357"`) or in
`AGILENT_82357_BOARDS`.

The adapters lose their firmware at power-off.  The backend uploads it
to any adapter without it when a board is first opened or resources are
listed.

## Command

`agilent_82357` (or `python -m pyvisa_agilent82357`):

- `find`: lists the adapters, with board number, model, state, serial
  number and USB port.
- `load-firmware`: uploads the firmware to every adapter without it.
- `scan [--board N | --serial S] [--timeout S] [--no-identify]`: serial
  polls every address but the adapter's own and prints those that
  answer, with their `*IDN?` replies.
- `query ADDRESS COMMAND [--board N | --serial S] [--timeout S]`: sends
  one command and prints the reply.

## Firmware

The firmware belongs to the adapters' maker, not this project.  The
package includes the images from Agilent's Windows driver 14.2.10005.0,
`82357a.hex` and `82357b.hex`; their
[NOTICE](src/pyvisa_agilent82357/firmware/NOTICE) gives the source and
checksums.  The adapters' guides are in
[third_party/keysight/](third_party/keysight/), outside the package.

## Tried

| Instrument | 82357A | 82357B |
|---|---|---|
| HP 33120A | yes | yes |
| HP 34401A | | yes |
| HP 436A | yes | |
| HP 5334B | yes | |
| HP 53132A | yes | |
| HP 8753A | yes | |
| HP E3631A | | yes |
| Keithley 2015 | yes | yes |
| Keysight 53230A | yes | |
| R&S SMB100A | yes | yes |

## Limits

- No secondary addresses, events, service requests, locks,
  `control_atn`, `pass_control` or parallel poll.
- `list_resources()` lists boards (`GPIB<n>::INTFC`), not instruments.
- `timeout` bounds a whole read or write.  Python ignores Ctrl-C during
  an infinite wait.
- Calls on one adapter take turns; calls on different adapters run
  concurrently, except while a session or the resource manager opens or
  closes, or adapters are listed.  Concurrent queries to one instrument
  need the caller's own lock.
- One process per adapter.

## Development

```sh
uv sync
uv run pre-commit install
uv run ruff format --check && uv run ruff check && uv run mypy && uv run pytest
```

`uv run --group docs pdoc -d markdown pyvisa_agilent82357` serves the
reference locally.

The tests run on a fake adapter and touch no USB device.  The fake,
`pyvisa_agilent82357.testing`, also serves tests of code that uses the
backend; its docstring shows how.

## License

MIT ([LICENSE](LICENSE)), except the firmware files, which belong to
their copyright holder and are under no license from this project
([NOTICE](src/pyvisa_agilent82357/firmware/NOTICE)).
