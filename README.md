# agilent-82357

Agilent/Keysight 82357A and 82357B USB/GPIB adapters in user space, on
[pyusb](https://github.com/pyusb/pyusb), as a
[pyvisa](https://github.com/pyvisa/pyvisa) backend.  No kernel module and
no linux-gpib library.

The distribution is `agilent-82357`; the package it installs is
`pyvisa_agilent82357`, the name pyvisa finds the backend `@agilent82357`
by.  The package is typed (`py.typed`).  Its docstrings are the
reference: `highlevel.py` (the backend: boards, sessions, what each call
sends, timeouts, attributes, errors) and `adapter.py` (the USB side and
protocol, sources, what was seen on the adapters, what is still to
check).

## Install

```sh
pip install agilent-82357
```

Not yet on PyPI: until it is, `uv sync` in a checkout, or
`pip install .` from one.

Python 3.11 or later.  pyusb needs a libusb 1.0 library (Debian:
`libusb-1.0-0`).

Tested on Linux only.  Windows should work with small changes,
untested: it needs WinUSB bound (e.g. with Zadig) to both of the
adapter's USB IDs, before and after firmware, and libusb-1.0 where pyusb
finds it.

### udev rule (Linux)

USB IDs, vendor `0957`: an 82357A is `0007` without firmware and `0107`
with; an 82357B is `0518` and `0718`.  A user other than root needs a
udev rule for all four, for example for the group `plugdev`, in
`/etc/udev/rules.d/99-agilent-82357.rules`:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0007", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0107", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0518", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0957", ATTR{idProduct}=="0718", GROUP="plugdev", MODE="0660"
```

Writing the file and reloading the rules need root:

```sh
udevadm control --reload
udevadm trigger
```

linux-gpib's own udev rules, if installed, upload the firmware with
`fxload`, and the kernel's `agilent_82357a` module then holds the
adapter; this package detaches it (not tried).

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

`GPIB<board>::<address>::INSTR` opens as pyvisa's `GPIBInstrument` and
`GPIB<board>::INTFC` as its `GPIBInterface`.  The first session on a
board sets the adapter up as system controller at primary address 21,
pulses IFC and asserts REN.  The adapter stays up until the resource
manager is closed, which idles it (REN falls) and gives up the USB
device; interpreter exit does the same.

### Boards

The board number names an adapter.

- By default the adapters are numbered from 0 in the order of their USB
  serial numbers.  One with no serial number of its own (it says the
  firmware's placeholder `US12345678`, or its serial number cannot be
  read) comes after those, by USB port.
- Or each board is given its serial number, before the `@` of the
  manager's argument:
  `pyvisa.ResourceManager("GPIB0=MY64433027,GPIB1=MY51234567@agilent82357")`.
  Only the boards named are then there.  The placeholder cannot be
  given.
- With nothing before the `@`, the environment variable
  `AGILENT_82357_BOARDS` is read in the same form:
  `AGILENT_82357_BOARDS=GPIB0=MY64433027,GPIB1=MY51234567`.
- An adapter without firmware has no serial number, so before the boards
  are numbered (a board's first open, and `list_resources()`) firmware is
  uploaded to every adapter that has none.

## Command

`agilent_82357`, or `python -m pyvisa_agilent82357`:

- `find` lists the adapters: for each that has firmware its board number
  by the default numbering, then model, state, USB serial number and USB
  port.  One without firmware has no board number yet, and nothing is
  uploaded.
- `load-firmware [FILE]` uploads the firmware to every adapter that has
  none, waits for each to come back and prints it, with its serial
  number.  A file is one model's, and refused when adapters of both
  models have none; a directory holds both.
- `query ADDRESS COMMAND [--board N | --serial S] [--timeout S]` sends
  one command to one primary address and prints the answer, through the
  backend.  `--board` is the board number (default 0), `--serial` the
  adapter's serial number instead.  Firmware is uploaded to every adapter
  without it, the bus is reset (IFC) and no device clear is sent.  A
  command nobody takes, or no answer, is a line on stderr and exit status
  1.

## Firmware

An adapter has no firmware until it is uploaded, at every power-up: once
to an 82357A, twice to an 82357B, which comes back from its first upload
still without it.

The firmware is not this project's: it is its copyright holder's, the
adapters' maker.  The two files are package data, in
[src/pyvisa_agilent82357/firmware/](src/pyvisa_agilent82357/firmware/):
`82357a_fw.hex` for the 82357A and `measat_releaseX1.8.hex` for the
82357B, from the Linux-GPIB project's firmware repository,
<https://github.com/fmhess/linux_gpib_firmware>, directory
`agilent_82357a/`.  The [NOTICE](src/pyvisa_agilent82357/firmware/NOTICE)
beside them has the commit and checksums.

The file uploaded is the one given (`load-firmware FILE`), else what
`AGILENT_82357_FIRMWARE` names, else the package's own, else the one in
`/usr/local/share/usb/agilent_82357a/` or
`/usr/share/usb/agilent_82357a/`; a directory stands for the file of
that name in it.

## Tried and not tried

Tried on an 82357A and an 82357B, each with a Keithley 2015 at address
22, through pyvisa's resource manager, `GPIBInstrument` and
`GPIBInterface`: write, read and query; `read_raw` to EOI and in 8-byte
chunks; `read_stb`; `clear`; a read that times out and the next query;
about 95 queries a second; `send_ifc`; `group_execute_trigger` and
`assert_trigger`; resources closed and opened again; both adapters open
at once; boards assigned by serial number, in the argument and in
`AGILENT_82357_BOARDS`; `control_ren` with `address_gtl`, `deassert` and
`asrt`.  Through the command: `find`, `load-firmware` with both adapters
at once and the package's own files, `query --serial`.

Not tried: an adapter that says the placeholder serial number; two
adapters of one model; an adapter unplugged while open; a second
instrument on a bus; an instrument that requests service; the other
`control_ren` modes; write and read on an `INTFC`, and its
`primary_address` set; `send_end` false; Ctrl-C during a wait with an
infinite timeout; SIGTERM.
`adapter.py`'s docstring lists what else is to check on an adapter.

## Limits

- No secondary addresses: a resource with one is refused at open.
- No events and no service requests (`wait_for_srq`); `read_stb` is a
  serial poll of one instrument.
- Instruments are not listed.  `list_resources("?*")` lists each board's
  `GPIB<n>::INTFC`; the default query, `?*::INSTR`, matches nothing.
- No locks, `control_atn`, `pass_control` or parallel poll.
- `timeout` bounds a whole read or write, its addressing included.
  During a wait with an infinite timeout Python takes no Ctrl-C.
- One thread at a time.

## A process killed outright

SIGKILL, or SIGTERM where the program has no handler for it (the package
installs none), runs no close.  The adapter is left up, REN asserted and
the instruments in remote.  The next bring-up unaddresses the bus, resets
the adapter's 9914 (REN falls and rises, IFC pulses) and pauses 100 ms
before anyone is addressed.

## Protocol

Agilent publishes no description of the adapters' USB protocol.
[docs/agilent_82357_protocol.md](docs/agilent_82357_protocol.md) is the
protocol and hardware model as read from the two firmware images, with
what to check on an adapter and what follows for the driver.

[tools/agilent_82357_listing.py](tools/agilent_82357_listing.py) prints
an annotated disassembly of either image.  It runs `dis51` (Debian
package `dis51`) from the entry points in an annotation file and applies
the file's names and comments:

```sh
uv run python tools/agilent_82357_listing.py tools/agilent_82357a.toml
uv run python tools/agilent_82357_listing.py tools/agilent_82357b.toml
```

The listings are not in the repository; the annotation files are.

The adapters' guides are in [third_party/keysight/](third_party/keysight/);
its [NOTICE](third_party/keysight/NOTICE) has their sources.  They are in
neither the wheel nor the source distribution.

## Development

Dependencies are managed with [uv](https://docs.astral.sh/uv/):

```sh
uv sync
uv run ruff format --check
uv run ruff check
uv run mypy
uv run pytest
```

`uv run pre-commit install` installs the hooks: the two ruff checks on
staged Python files, and `.githooks/commit-msg`, which refuses a message
that credits an AI assistant ([AGENTS.md](AGENTS.md)).

The tests run on a fake adapter (`tests/fake_agilent_82357.py`) and
touch no USB device.  Two tests of the listing tool need `dis51` and are
skipped without it.

## License

The code is under the MIT license ([LICENSE](LICENSE)).  The firmware
files are not: they are their copyright holder's, no license to them is
granted by their presence here, and the MIT license does not apply to
them ([NOTICE](src/pyvisa_agilent82357/firmware/NOTICE)).  The package
metadata says so as `MIT AND LicenseRef-Agilent-82357-firmware`, with
both files as license files.
