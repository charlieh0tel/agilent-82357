# agilent-82357

A [pyvisa](https://github.com/pyvisa/pyvisa) backend for the
Agilent/Keysight 82357A and 82357B USB/GPIB adapters, in user space on
[pyusb](https://github.com/pyusb/pyusb): no kernel module, no
linux-gpib.

The docstrings are the reference: `highlevel.py` for the backend
(boards, sessions, what each call sends, timeouts, attributes, errors),
`adapter.py` for the USB side and protocol.

## Install

```sh
pip install agilent-82357
```

Python 3.11 or later, and libusb 1.0 (Debian: `libusb-1.0-0`).

Tested on Linux only.  Windows should work with small changes,
untested: it needs WinUSB bound (e.g. with Zadig) to both of the
adapter's USB IDs, before and after firmware, and libusb-1.0 where pyusb
finds it.

### udev rule (Linux)

A user other than root needs access to vendor `0957`, products `0007`
and `0107` (82357A without and with firmware) and `0518` and `0718`
(82357B), for example in `/etc/udev/rules.d/99-agilent-82357.rules`:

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

`GPIB<board>::<address>::INSTR` and `GPIB<board>::INTFC` are supported.
The adapter is system controller at address 21 and stays up, REN
asserted, until the resource manager is closed.

Boards are numbered from 0 by adapter serial number.  To pin them,
name the serial numbers before the `@`
(`"GPIB0=MY64433027,GPIB1=MY51234567@agilent82357"`) or in
`AGILENT_82357_BOARDS` in the same form.

An adapter has no firmware until it is uploaded, at every power-up.  The
backend uploads it to every adapter without it when a board is first
opened or resources are listed.

## Command

`agilent_82357` (or `python -m pyvisa_agilent82357`):

- `find`: the adapters, with board number, model, state, serial number
  and USB port.
- `load-firmware`: upload the firmware to every adapter without it.
- `scan [--board N | --serial S] [--timeout S] [--no-identify]`: serial
  poll every address but the adapter's own and print those that answer,
  with their answers to `*IDN?`.
- `query ADDRESS COMMAND [--board N | --serial S] [--timeout S]`: send
  one command and print the answer.

## Firmware

The firmware is not this project's; it is its copyright holder's, the
adapters' maker.  The package includes the images in Agilent's Windows
driver 14.2.10005.0, `82357a.hex` and `82357b.hex`.  Their
[NOTICE](src/pyvisa_agilent82357/firmware/NOTICE) has the source and
checksums.

## Tried

| Instrument | Adapter | Address | Tried |
|---|---|---|---|
| HP 33120A | 82357B | 10 | write, query, `clear`, serial poll, queries in a thread while the 82357A was busy |
| HP 5334B | 82357A | 10 | write, read, `read_raw`, query, `read_stb`, `clear`, read timeouts |
| HP 53132A | 82357A | 3 | query, `read_stb`, queries in a thread beside the 8753A and beside the 5334B |
| HP 8753A | 82357A | 16 | query, serial poll, queries in a thread beside the 53132A |
| Keithley 2015 | 82357A | 22 | write, read, query, `read_raw` to EOI and in 8-byte chunks, `read_stb`, `clear`, a read timeout, about 95 queries a second, `send_ifc`, `assert_trigger`, group execute trigger, `control_ren`, a 17 kB read |
| Keithley 2015 | 82357B | 22 | the same but the 17 kB read; `control_ren` seen at the front panel |
| R&S SMB100A | 82357A | 28 | write, query, `clear` |
| R&S SMB100A | 82357B | 28 | write, query, `clear`, `read_stb`, `control_ren`, a read timeout |

Also: both adapters at once, from one process and from threads; two
instruments on one bus; resources closed and opened again; boards
assigned by serial number; two processes uploading firmware at once;
the command's `find`, `load-firmware`, `scan` and `query`.

## Limits

- No secondary addresses, events, service requests, locks,
  `control_atn`, `pass_control` or parallel poll.
- `list_resources()` lists boards (`GPIB<n>::INTFC`), not instruments.
- `timeout` bounds a whole read or write.  During an infinite wait
  Python takes no Ctrl-C.
- Threads take turns on an adapter: a call waits for another thread's
  on the same adapter, not on another, except while a session or the
  resource manager is being opened or closed, or adapters listed.  Two
  threads' queries to one instrument need a lock of the caller's.
- One process at a time on an adapter.

## Protocol

Agilent publishes no description of the USB protocol.
[docs/agilent_82357_protocol.md](docs/agilent_82357_protocol.md) has it
as read from the firmware images;
[tools/agilent_82357_listing.py](tools/agilent_82357_listing.py) prints
an annotated disassembly (needs `dis51`).  The adapters' guides are in
[third_party/keysight/](third_party/keysight/), outside the package.

## Development

```sh
uv sync
uv run pre-commit install
uv run ruff format --check && uv run ruff check && uv run mypy && uv run pytest
```

The tests run on a fake adapter and touch no USB device.  The fake is
`pyvisa_agilent82357.testing`, for tests of code that uses the backend
too; its docstring shows how.

## License

MIT ([LICENSE](LICENSE)), except the firmware files, which are their
copyright holder's and under no license from this project
([NOTICE](src/pyvisa_agilent82357/firmware/NOTICE)).
